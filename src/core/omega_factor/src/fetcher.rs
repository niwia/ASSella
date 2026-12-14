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
use std::future::Future;
use std::pin::Pin;
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

use crate::types::{ChunkId, DepotId};
use bytes::Bytes;
use futures_util::StreamExt;
use tokio::sync::{Mutex, Notify, RwLock};
use tokio_util::sync::CancellationToken;

use crate::cdn::{HostHint, Server};
use crate::error::OmegaError;
use crate::session::{is_config_broker_error, TokenBroker, CONFIG_ERROR_PREFIX};

// ---------------------------------------------------------------------------
// Control: pause / cancel / live limits shared with the embedding caller.
// ---------------------------------------------------------------------------

struct Bucket {
    tokens: f64,
    last: Instant,
    /// Configured speed cap (0 = unlimited) and whether it has been
    /// explicitly initialized (by `new_with_speed_limit`, any
    /// `set_speed_limit`, or `initialize_speed_limit_if_unset`). Kept
    /// under this ONE lock together with the token state so engine
    /// startup resolution (`initialize_speed_limit_if_unset`) and live
    /// setters serialize atomically: a live setter can never be
    /// overwritten by a racing startup initialization.
    speed_bps: u64,
    speed_initialized: bool,
}

/// Live job control. Cheap to clone (all `Arc` internals); the stdio worker
/// mutates it from a stdin-command thread while downloads run.
pub struct Control {
    paused: AtomicBool,
    limit: AtomicUsize,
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
    /// Historical constructor: unlimited and *uninitialized* — the
    /// engine may still adopt a job request's initial cap onto it
    /// exactly once at job start.
    pub fn new(limit: usize) -> Arc<Self> {
        Self::build(limit, 0, false)
    }

    /// Construct with an initial speed cap (`speed_bps`, 0 = unlimited)
    /// already in effect *and initialized*, so the cap applies before
    /// the first network read and before any live command is accepted.
    /// An initialized Control is authoritative: the engine resolves the
    /// job's effective cap from it (one source for persistence/events)
    /// and never reapplies a request cap over it.
    pub fn new_with_speed_limit(limit: usize, speed_bps: u64) -> Arc<Self> {
        Self::build(limit, speed_bps, true)
    }

    fn build(limit: usize, speed_bps: u64, speed_initialized: bool) -> Arc<Self> {
        Arc::new(Self {
            paused: AtomicBool::new(false),
            limit: AtomicUsize::new(limit.max(1)),
            cancel: CancellationToken::new(),
            notify: Notify::new(),
            active: std::sync::Mutex::new(0),
            bucket: std::sync::Mutex::new(Bucket {
                tokens: 0.0,
                last: Instant::now(),
                speed_bps,
                speed_initialized,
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

    /// 0 = unlimited. Explicitly configuring the cap marks it
    /// initialized under the bucket lock: subsequent engine startup
    /// resolution treats the Control value as authoritative and never
    /// resets it.
    pub fn set_speed_limit(&self, bps: u64) {
        {
            let mut b = self
                .bucket
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner());
            b.speed_bps = bps;
            b.speed_initialized = true;
            b.tokens = 0.0;
            b.last = Instant::now();
        }
        self.notify.notify_waiters();
    }

    pub fn speed_limit(&self) -> u64 {
        self.bucket.lock().map(|b| b.speed_bps).unwrap_or(0)
    }

    pub fn speed_limit_initialized(&self) -> bool {
        self.bucket
            .lock()
            .map(|b| b.speed_initialized)
            .unwrap_or(false)
    }

    /// Atomically initialize the cap to `bps` ONLY if not already
    /// initialized, under the same bucket lock `set_speed_limit` takes,
    /// and return the effective cap. A live setter racing startup can
    /// therefore never be overwritten by initialization: either the
    /// setter takes the lock first (initialization observes and returns
    /// its value untouched) or initialization takes it first (the
    /// setter, called later, overwrites normally). This is the ONLY
    /// startup-resolution primitive — never check-then-set with
    /// separate atomics.
    pub fn initialize_speed_limit_if_unset(&self, bps: u64) -> u64 {
        let (effective, changed) = {
            let mut b = self
                .bucket
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner());
            if b.speed_initialized {
                (b.speed_bps, false)
            } else {
                b.speed_bps = bps;
                b.speed_initialized = true;
                b.tokens = 0.0;
                b.last = Instant::now();
                (bps, true)
            }
        };
        if changed {
            self.notify.notify_waiters();
        }
        effective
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

    /// Non-blocking `acquire`: take a concurrency slot only if one is
    /// free right now (not paused, not cancelled, below the limit).
    /// Used for hedged duplicate requests, which must count toward the
    /// same global ceiling as primary fetches: under cap=1 the primary
    /// holds the only slot, so hedging simply does not start (waiting
    /// for a slot would stall polling the primary attempt).
    pub fn try_acquire(self: &Arc<Self>) -> Option<Permit> {
        if self.cancel.is_cancelled() || self.paused.load(Ordering::SeqCst) {
            return None;
        }
        let mut active = self.active.lock().ok()?;
        if *active < self.limit() {
            *active += 1;
            Some(Permit {
                control: self.clone(),
            })
        } else {
            None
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
            if self.paused.load(Ordering::SeqCst) {
                // Pause holds an in-flight (already-received) piece too,
                // not just new acquisitions: wait here without consuming
                // bucket tokens until resume (or cancellation). The
                // bucket's `last` is left untouched, so any accrual
                // during the pause stays bounded by the existing
                // max-burst cap when the transfer resumes.
                tokio::select! {
                    biased;
                    _ = self.cancel.cancelled() => return Err(FetchError::Cancelled),
                    _ = self.notify.notified() => {}
                    _ = tokio::time::sleep(Duration::from_millis(100)) => {}
                }
                continue;
            }
            let rate = self.speed_limit();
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

// ---------------------------------------------------------------------------
// Active-network-time waits (deadlines exclude deliberate pause/throttle)
// ---------------------------------------------------------------------------

/// Outcome of [`wait_active`].
enum ActiveWait<T> {
    Done(T),
    /// Active-time budget exhausted (genuine network stall/trickle).
    Timeout,
    Cancelled,
}

/// Poll `fut` until it completes, the active-time `budget` is exhausted,
/// or the job is cancelled — excluding deliberate pause time from the
/// budget. Wall time spent paused (at entry or entered mid-wait, via
/// `Control` notifications, rechecked at ≤100ms slices) is reported as
/// the returned excluded duration and never counts against `budget`, so
/// a healthy transfer paused past its deadline still completes after
/// resume, while a genuinely stalled network still times out. The
/// future is retained across slices (`&mut`), never dropped mid-poll.
async fn wait_active<T, F>(
    control: &Control,
    budget: Duration,
    fut: &mut F,
) -> (ActiveWait<T>, Duration)
where
    F: Future<Output = T> + Unpin,
{
    let mut spent = Duration::ZERO;
    let mut excluded = Duration::ZERO;
    loop {
        if control.cancel.is_cancelled() {
            return (ActiveWait::Cancelled, excluded);
        }
        if control.is_paused() {
            let wait_start = Instant::now();
            tokio::select! {
                biased;
                _ = control.cancel.cancelled() => return (ActiveWait::Cancelled, excluded),
                _ = control.notify.notified() => {}
                _ = tokio::time::sleep(Duration::from_millis(100)) => {}
            }
            excluded += wait_start.elapsed();
            continue;
        }
        if spent >= budget {
            return (ActiveWait::Timeout, excluded);
        }
        let slice = budget.saturating_sub(spent).min(Duration::from_millis(100));
        let seg_start = Instant::now();
        let timed = tokio::time::timeout(slice, &mut *fut);
        tokio::pin!(timed);
        tokio::select! {
            biased;
            _ = control.cancel.cancelled() => return (ActiveWait::Cancelled, excluded),
            r = &mut timed => {
                spent += seg_start.elapsed();
                match r {
                    Ok(v) => return (ActiveWait::Done(v), excluded),
                    Err(_) => continue,
                }
            }
            _ = control.notify.notified() => {
                // Pause/limit changed during this slice: charge at most
                // the slice (<=100ms) and re-evaluate at the loop top.
                spent += seg_start.elapsed().min(slice);
                continue;
            }
        }
    }
}

/// Wall elapsed since `started` minus deliberate waits (pause excluded
/// by `wait_active` plus time spent inside `Control::throttle`, which
/// covers both bucket waits under contention and pause-while-throttled).
/// All attempt network budgets and reported latency/bps use this
/// active-network time, never raw wall time. The budgets themselves
/// are FIXED functions of the attempt deadline only — the bandwidth
/// cap never enters them, so raising/lowering the cap (live or at
/// header time) can never stretch or shrink a network stall bound.
fn active_elapsed_since(started: Instant, deliberate: Duration) -> Duration {
    started.elapsed().saturating_sub(deliberate)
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
    NetConfig(String),
    #[error("{0}")]
    NotFound(String),
    #[error("{0}")]
    BrokerTransient(String),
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
    /// Depot -> instant until which this host is excluded for that depot
    /// after a 401/403. Bounded TTL (see `AUTH_MARK_TTL`): a transient CM
    /// outage during token minting must not brick the depot on this host
    /// for the rest of the job.
    auth_depots: HashMap<u32, Instant>,
}

impl ServerState {
    fn auth_blocked(&self, depot_id: u32) -> bool {
        self.auth_depots
            .get(&depot_id)
            .is_some_and(|&until| until > Instant::now())
    }
}

struct PoolInner {
    states: Vec<ServerState>,
    cursor: usize,
    pick_counter: u64,
    generation: u64,
}

pub struct Pool {
    inner: Arc<Mutex<PoolInner>>,
    control: Arc<Control>,
    len: AtomicUsize,
}

/// How long a 401/403 auth exclusion lasts without a successful fetch
/// clearing it (or a fresh 403 re-marking it).
const AUTH_MARK_TTL: Duration = Duration::from_secs(180);
/// Total budget for waiting on an available host (`Pick::Wait`) within one
/// chunk fetch. Cooldowns cap at 30s, so this comfortably covers rotation
/// while guaranteeing a wedged pool fails the chunk instead of hanging.
const PICK_WAIT_BUDGET: Duration = Duration::from_secs(120);
/// Maximum consecutive token refreshes for one `(depot, host)` without an
/// intervening HTTP 200 success (bounds persistent rejection of fresh tokens).
const MAX_TOKEN_REFRESHES_PER_HOST: u32 = 2;
/// Default ceiling for one chunk's on-wire body when the manifest carries
/// no compressed size. Real Steam chunks are ~1 MiB; 64 MiB is generous
/// headroom that still stops a rogue endpoint from OOMing the worker.
pub const DEFAULT_MAX_CHUNK_WIRE_BYTES: usize = 64 * 1024 * 1024;

/// RAII lease on one host's `in_flight` slot, incremented by `Pool::pick` /
/// `Pool::pick_hedge_peer`.
///
/// Normal completion paths call `disarm()` after their explicit
/// `report_success`/`report_failure` bookkeeping (which performs the
/// decrement). If the owning future is dropped first — a sibling file task
/// failed and its remaining chunk futures are cancelled — `Drop` releases
/// the slot instead of leaking it for the life of the pool. Leaked slots
/// previously saturated every host and spun sibling depots in `Pick::Wait`
/// forever.
pub struct Lease {
    inner: Arc<Mutex<PoolInner>>,
    idx: usize,
    gen: u64,
    armed: bool,
}

impl Lease {
    fn new(inner: Arc<Mutex<PoolInner>>, idx: usize, gen: u64) -> Self {
        Self {
            inner,
            idx,
            gen,
            armed: true,
        }
    }

    pub fn idx(&self) -> usize {
        self.idx
    }

    pub fn gen(&self) -> u64 {
        self.gen
    }

    /// The explicit report path already released this slot; `Drop` becomes
    /// a no-op.
    pub fn disarm(&mut self) {
        self.armed = false;
    }
}

impl Drop for Lease {
    fn drop(&mut self) {
        if !self.armed {
            return;
        }
        self.armed = false;
        let idx = self.idx;
        let gen = self.gen;
        match self.inner.try_lock() {
            Ok(mut guard) => {
                if guard.generation == gen {
                    if let Some(st) = guard.states.get_mut(idx) {
                        st.in_flight = st.in_flight.saturating_sub(1);
                    }
                }
            }
            Err(_) => {
                // Contended: hand the release to the runtime. Outside a
                // runtime (sync test drops) there is nobody to spawn on;
                // the pool is discarded with the test anyway.
                if let Ok(handle) = tokio::runtime::Handle::try_current() {
                    let inner = self.inner.clone();
                    handle.spawn(async move {
                        let mut guard = inner.lock().await;
                        if guard.generation == gen {
                            if let Some(st) = guard.states.get_mut(idx) {
                                st.in_flight = st.in_flight.saturating_sub(1);
                            }
                        }
                    });
                }
            }
        }
    }
}

enum Pick {
    Ready { lease: Lease },
    Wait { duration: Duration },
    AllAuthRequired,
}

/// RAII guard on one of the (max 2) hedge slots: released on drop, with
/// `disarm()` for paths that release explicitly. A dropped hedge future
/// (sibling failure cancelling the owning task) used to leak the slot for
/// the rest of the job, silently disabling hedging.
struct HedgeSlotGuard {
    counter: Arc<AtomicUsize>,
    armed: bool,
}

impl Drop for HedgeSlotGuard {
    fn drop(&mut self) {
        if self.armed {
            self.armed = false;
            let _ = self
                .counter
                .try_update(Ordering::SeqCst, Ordering::SeqCst, |v| {
                    Some(v.saturating_sub(1))
                });
        }
    }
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
            inner: Arc::new(Mutex::new(PoolInner {
                states: Self::build_states(servers, hints),
                cursor: 0,
                pick_counter: 0,
                generation: 0,
            })),
            control,
            len: AtomicUsize::new(len),
        }
    }

    fn build_states(servers: Vec<Server>, hints: &HashMap<String, HostHint>) -> Vec<ServerState> {
        servers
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
                    auth_depots: HashMap::new(),
                }
            })
            .collect()
    }

    pub async fn replace_servers(&self, servers: Vec<Server>, hints: &HashMap<String, HostHint>) {
        let new_len = servers.len();
        let mut inner = self.inner.lock().await;
        inner.generation = inner.generation.wrapping_add(1);
        inner.states = Self::build_states(servers, hints);
        inner.cursor = 0;
        self.len.store(new_len, Ordering::Release);
    }

    pub fn len(&self) -> usize {
        self.len.load(Ordering::Acquire)
    }

    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }

    pub async fn eligible_count(&self, depot_id: u32) -> usize {
        self.inner
            .lock()
            .await
            .states
            .iter()
            .filter(|st| !st.auth_blocked(depot_id))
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
            .filter(|st| !st.auth_blocked(depot_id))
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
            .filter(|s| s.samples > 0 && !s.auth_blocked(depot_id))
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
            if st.auth_blocked(depot_id) {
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
            let gen = inner.generation;
            return Pick::Ready {
                lease: Lease::new(self.inner.clone(), idx, gen),
            };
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
    async fn pick_hedge_peer(&self, depot_id: u32, primary_idx: usize) -> Option<Lease> {
        let mut inner = self.inner.lock().await;
        let n = inner.states.len();
        let now = Instant::now();
        let cap = self.per_host_cap(n);
        let mut best: Option<(usize, f64)> = None;
        for (idx, st) in inner.states.iter().enumerate() {
            if idx == primary_idx || st.auth_blocked(depot_id) {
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
            let gen = inner.generation;
            Some(Lease::new(self.inner.clone(), idx, gen))
        } else {
            None
        }
    }

    async fn server(&self, idx: usize) -> Option<Server> {
        self.inner
            .lock()
            .await
            .states
            .get(idx)
            .map(|st| st.server.clone())
    }

    async fn attempt_deadline(&self, idx: usize) -> Duration {
        let inner = self.inner.lock().await;
        let lat = inner
            .states
            .get(idx)
            .map(|s| s.ewma_latency_ms)
            .unwrap_or(0.0);
        if lat > 0.0 {
            Duration::from_millis((lat * 4.0).clamp(4_000.0, 60_000.0) as u64)
        } else if inner.states.len() <= 1 {
            // Single-host pools (e.g. LanCache) have nowhere to rotate, so
            // tolerate slower initial links before timing out.
            Duration::from_secs(30)
        } else {
            Duration::from_secs(15)
        }
    }

    async fn hedge_delay(&self, idx: usize) -> Duration {
        let inner = self.inner.lock().await;
        let lat = inner
            .states
            .get(idx)
            .map(|s| s.ewma_latency_ms)
            .unwrap_or(0.0);
        if lat > 0.0 {
            Duration::from_millis((lat * 2.0).clamp(1_000.0, 10_000.0) as u64)
        } else {
            Duration::from_millis(1_500)
        }
    }

    async fn release_neutral(&self, idx: usize, gen: u64) {
        let mut inner = self.inner.lock().await;
        if inner.generation != gen {
            return;
        }
        if let Some(st) = inner.states.get_mut(idx) {
            st.in_flight = st.in_flight.saturating_sub(1);
        }
    }

    #[cfg(test)]
    async fn record_latency(&self, idx: usize, latency_ms: f64) {
        let gen = self.inner.lock().await.generation;
        self.record_latency_gen(idx, gen, latency_ms).await;
    }

    /// Record a latency sample without success/failure bookkeeping (used
    /// for attempt-deadline expiries so slow hosts learn longer deadlines).
    async fn record_latency_gen(&self, idx: usize, gen: u64, latency_ms: f64) {
        if latency_ms <= 0.0 {
            return;
        }
        let mut inner = self.inner.lock().await;
        if inner.generation != gen {
            return;
        }
        if let Some(st) = inner.states.get_mut(idx) {
            st.ewma_latency_ms = if st.ewma_latency_ms == 0.0 {
                latency_ms
            } else {
                st.ewma_latency_ms * 0.8 + latency_ms * 0.2
            };
        }
    }

    async fn report_success_gen(&self, idx: usize, gen: u64, bps: f64, latency_ms: f64) {
        let mut inner = self.inner.lock().await;
        if inner.generation != gen {
            return;
        }
        let Some(st) = inner.states.get_mut(idx) else {
            return;
        };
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

    #[cfg(test)]
    async fn report_success(&self, idx: usize, bps: f64, latency_ms: f64) {
        let gen = self.inner.lock().await.generation;
        self.report_success_gen(idx, gen, bps, latency_ms).await;
    }

    async fn report_failure_gen(
        &self,
        idx: usize,
        gen: u64,
        depot_id: u32,
        retry_after: Option<Duration>,
        auth_required: bool,
    ) {
        let mut inner = self.inner.lock().await;
        if inner.generation != gen {
            return;
        }
        let Some(st) = inner.states.get_mut(idx) else {
            return;
        };
        st.in_flight = st.in_flight.saturating_sub(1);
        st.failures += 1;
        if auth_required {
            st.auth_depots
                .insert(depot_id, Instant::now() + AUTH_MARK_TTL);
            return;
        }
        let cooldown = retry_after.unwrap_or_else(|| {
            let secs = (2u64 << st.failures.min(4)).min(30);
            Duration::from_secs(secs)
        });
        let until = Instant::now() + cooldown;
        st.cooldown_until = Some(match st.cooldown_until {
            Some(existing) if existing > until => existing,
            _ => until,
        });
    }

    #[cfg(test)]
    async fn report_failure(
        &self,
        idx: usize,
        depot_id: u32,
        retry_after: Option<Duration>,
        auth_required: bool,
    ) {
        let gen = self.inner.lock().await.generation;
        self.report_failure_gen(idx, gen, depot_id, retry_after, auth_required)
            .await;
    }

    /// Penalize a host whose transport succeeded but whose payload failed
    /// verification (bad decode/checksum): record a failure + exponential
    /// cooldown so the refetch rotates elsewhere. Unlike `report_failure`
    /// this does not touch `in_flight` — the successful transport already
    /// released its lease via `report_success`.
    async fn penalize(&self, idx: usize) {
        let mut inner = self.inner.lock().await;
        let Some(st) = inner.states.get_mut(idx) else {
            return;
        };
        st.failures += 1;
        let secs = (2u64 << st.failures.min(4)).min(30);
        let until = Instant::now() + Duration::from_secs(secs);
        st.cooldown_until = Some(match st.cooldown_until {
            Some(existing) if existing > until => existing,
            _ => until,
        });
    }

    /// A fetch succeeded on this host for this depot: any earlier auth
    /// exclusion for the pair is stale (token now cached / CM recovered).
    async fn clear_auth_gen(&self, idx: usize, gen: u64, depot_id: u32) {
        let mut inner = self.inner.lock().await;
        if inner.generation != gen {
            return;
        }
        if let Some(st) = inner.states.get_mut(idx) {
            st.auth_depots.remove(&depot_id);
        }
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
        let addr = crate::session::validate_proxy_url(p, false).map_err(|e| {
            OmegaError::Config(e.trim_start_matches(CONFIG_ERROR_PREFIX).to_owned())
        })?;
        // Match CM's proxy-side DNS: reqwest resolves plain socks5 locally.
        let remote_dns;
        let url = if addr.scheme == "socks5" {
            let (_, endpoint) = p.trim().split_once("://").expect("validated proxy scheme");
            remote_dns = format!("socks5h://{endpoint}");
            &remote_dns
        } else {
            p.trim()
        };
        let proxy = reqwest::Proxy::all(url)
            // Never echo the proxy URL itself: it may embed credentials.
            .map_err(|_| OmegaError::Config("invalid proxy configuration".to_owned()))?;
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
        /// Bounded fallback category when this failure makes a LAN cache unusable.
        fallback_category: Option<&'static str>,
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

/// Resolution returned when an unusable LAN cache falls back to public CDN.
pub struct LancacheFallbackResult {
    pub servers: Vec<Server>,
    pub hints: HashMap<String, HostHint>,
    pub token_broker: Option<Arc<dyn TokenBroker>>,
}

/// Single-flight fallback hook supplied by `LazyFetcher` for `ServerSource::Lancache`.
pub trait LancacheFallback: Send + Sync {
    fn resolve_directory(
        &self,
        reason_category: &'static str,
    ) -> Pin<Box<dyn Future<Output = Result<LancacheFallbackResult, FetchError>> + Send + '_>>;
}

enum FallbackProgress {
    Untried,
    Switched,
    Failed(String),
}

/// Diagnostic for a pool-wait budget expiry. A transient token-broker
/// failure retained from earlier in the fetch is appended alongside the
/// wait-timeout context so the outage is not lost when every host is
/// cooling down / saturated.
fn pool_wait_timeout_message(depot_id: u32, transient_broker_error: Option<&str>) -> String {
    match transient_broker_error {
        Some(diagnostic) => format!(
            "timed out waiting for an available CDN server for depot {}: {}",
            depot_id, diagnostic
        ),
        None => format!(
            "timed out waiting for an available CDN server for depot {}",
            depot_id
        ),
    }
}

pub struct SmartFetcher {
    client: reqwest::Client,
    pool: Arc<Pool>,
    control: Arc<Control>,
    app_id: u32,
    allow_hedging: bool,
    token_broker: RwLock<Option<Arc<dyn TokenBroker>>>,
    tokens: Mutex<HashMap<(u32, String), String>>,
    refresh_counts: Mutex<HashMap<(u32, String), u32>>,
    lancache_fallback: Option<Arc<dyn LancacheFallback>>,
    fallback_gate: Mutex<FallbackProgress>,
    fallback_active: AtomicBool,
    auth_needed: AtomicBool,
    auth_recovery_count: AtomicU64,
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
            token_broker: RwLock::new(token_broker),
            tokens: Mutex::new(HashMap::new()),
            refresh_counts: Mutex::new(HashMap::new()),
            lancache_fallback: None,
            fallback_gate: Mutex::new(FallbackProgress::Untried),
            fallback_active: AtomicBool::new(false),
            auth_needed: AtomicBool::new(false),
            auth_recovery_count: AtomicU64::new(0),
            wire_bytes: Arc::new(AtomicU64::new(0)),
            fetched_chunks: Arc::new(AtomicU64::new(0)),
            retries: Arc::new(AtomicU64::new(0)),
            hedge_inflight: Arc::new(AtomicUsize::new(0)),
        }
    }

    pub fn with_lancache_fallback(mut self, fallback: Arc<dyn LancacheFallback>) -> Self {
        self.lancache_fallback = Some(fallback);
        self
    }

    pub fn auth_needed(&self) -> bool {
        self.auth_needed.load(Ordering::Relaxed)
    }

    pub fn auth_recovery_count(&self) -> u64 {
        self.auth_recovery_count.load(Ordering::Relaxed)
    }

    pub fn fallback_occurred(&self) -> bool {
        self.fallback_active.load(Ordering::Acquire)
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
                auth_depots: st.auth_depots.keys().copied().collect(),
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
        max_wire_bytes: Option<usize>,
    ) -> AttemptOutcome {
        let started = Instant::now();
        let url = server.chunk_url(depot_id.0, &chunk_id.to_string(), token_suffix);
        let mut req = self.client.get(&url);
        if server.vhost != server.host {
            req = req.header(reqwest::header::HOST, &server.vhost);
        }

        // Header deadline in active-network time: deliberate pause time
        // during the header wait is excluded and carried into the
        // body's deliberate-wait accounting below.
        let mut send_fut = Box::pin(req.send());
        let (send_result, mut deliberate_wait) =
            match wait_active(&self.control, deadline, &mut send_fut).await {
                (ActiveWait::Done(r), excluded) => (r, excluded),
                (ActiveWait::Timeout, _) => {
                    return AttemptOutcome::Retryable {
                        message: format!(
                            "header deadline ({:.1}s) expired on {}",
                            deadline.as_secs_f64(),
                            server.host
                        ),
                        retry_after: None,
                        auth_required: false,
                        not_found: false,
                        fallback_category: Some("timeout"),
                        timed_out: true,
                        latency_ms: deadline.as_secs_f64() * 1000.0,
                    }
                }
                (ActiveWait::Cancelled, _) => return AttemptOutcome::Cancelled,
            };
        let resp = match send_result {
            Ok(r) => r,
            Err(e) => {
                let is_timeout = e.is_timeout();
                let cat = if is_timeout {
                    "timeout"
                } else {
                    "connect_error"
                };
                return AttemptOutcome::Retryable {
                    // without_url(): reqwest embeds the full request URL in
                    // its Display, which would leak ?__token__=… into logs.
                    message: format!("transport error from {}: {}", server.host, e.without_url()),
                    retry_after: None,
                    auth_required: false,
                    not_found: false,
                    fallback_category: Some(cat),
                    timed_out: is_timeout,
                    latency_ms: 0.0,
                };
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
            let fallback_category = if auth {
                Some("auth_required")
            } else if not_found {
                Some("http_not_found")
            } else if status.is_server_error() || status == reqwest::StatusCode::TOO_MANY_REQUESTS {
                Some("http_unavailable")
            } else {
                None
            };
            return AttemptOutcome::Retryable {
                message: format!("HTTP {} from {}", status.as_u16(), server.host),
                retry_after,
                auth_required: auth,
                not_found,
                fallback_category,
                timed_out: false,
                latency_ms: 0.0,
            };
        }

        let cap = resp.content_length().unwrap_or(0).min(4 * 1024 * 1024) as usize;
        // Hard ceiling on the accumulated body: without it a buggy/malicious
        // endpoint (or MITM proxy) can stream gigabytes into this Vec before
        // any size validation runs. Callers pass the manifest's expected
        // compressed size (+ slack); `None` falls back to a generous default
        // (real Steam chunks are ~1 MiB on the wire).
        let wire_cap = max_wire_bytes
            .unwrap_or(DEFAULT_MAX_CHUNK_WIRE_BYTES)
            .min(DEFAULT_MAX_CHUNK_WIRE_BYTES);
        // All body bounds below use ACTIVE network time: wall time minus
        // deliberate waits (pause time excluded by `wait_active`, plus
        // time inside `Control::throttle` — bucket waits under global
        // contention and pause-while-throttled). The budget is FIXED:
        // the attempt `deadline` bounds the whole attempt's active time
        // (headers + body) regardless of the bandwidth cap, at header
        // time or changed live mid-transfer. The cap only paces
        // `throttle` (excluded deliberate time), so it can never stretch
        // a network stall bound (a 1-byte-per-59s trickle refuses at
        // `deadline` of active time in every cap state), and a healthy
        // self-throttled transfer needs no cap-derived extension because
        // its throttle waits never count as active time.
        let mut body: Vec<u8> = Vec::with_capacity(cap);
        let mut stream = resp.bytes_stream();
        loop {
            let active_elapsed = active_elapsed_since(started, deliberate_wait);
            let remaining = deadline.saturating_sub(active_elapsed);
            if remaining.is_zero() {
                return AttemptOutcome::Retryable {
                    message: format!("body deadline expired on {}", server.host),
                    retry_after: None,
                    auth_required: false,
                    not_found: false,
                    fallback_category: Some("timeout"),
                    timed_out: true,
                    latency_ms: active_elapsed.as_secs_f64() * 1000.0,
                };
            }
            let piece_timeout = remaining;
            let mut next_fut = Box::pin(stream.next());
            let (piece_outcome, excluded) =
                wait_active(&self.control, piece_timeout, &mut next_fut).await;
            deliberate_wait += excluded;
            let piece = match piece_outcome {
                ActiveWait::Done(item) => item,
                ActiveWait::Cancelled => return AttemptOutcome::Cancelled,
                ActiveWait::Timeout => {
                    return AttemptOutcome::Retryable {
                        message: format!("stream stalled on {}", server.host),
                        retry_after: None,
                        auth_required: false,
                        not_found: false,
                        fallback_category: Some("timeout"),
                        timed_out: true,
                        latency_ms: active_elapsed_since(started, deliberate_wait).as_secs_f64()
                            * 1000.0,
                    }
                }
            };
            match piece {
                Some(Ok(bytes)) => {
                    // Receive-time wire accounting: bytes counts the moment
                    // they arrive, so failed attempts and dropped hedge
                    // losers are honestly included in wire totals.
                    self.wire_bytes
                        .fetch_add(bytes.len() as u64, Ordering::Relaxed);
                    // Time inside throttle is deliberate (bucket wait
                    // under contention and/or pause): exclude it from
                    // every active-time bound and from reported latency.
                    let throttle_start = Instant::now();
                    let throttle_result = self.control.throttle(bytes.len()).await;
                    deliberate_wait += throttle_start.elapsed();
                    if let Err(e) = throttle_result {
                        return match e {
                            FetchError::Cancelled => AttemptOutcome::Cancelled,
                            other => AttemptOutcome::Retryable {
                                message: other.to_string(),
                                retry_after: None,
                                auth_required: false,
                                not_found: false,
                                fallback_category: None,
                                timed_out: false,
                                latency_ms: 0.0,
                            },
                        };
                    }
                    if body.len().saturating_add(bytes.len()) > wire_cap {
                        return AttemptOutcome::Retryable {
                            message: format!(
                                "chunk body from {} exceeded {}-byte cap",
                                server.host, wire_cap
                            ),
                            retry_after: None,
                            auth_required: false,
                            not_found: false,
                            fallback_category: Some("stream_error"),
                            timed_out: false,
                            latency_ms: active_elapsed_since(started, deliberate_wait)
                                .as_secs_f64()
                                * 1000.0,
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
                        fallback_category: Some("stream_error"),
                        timed_out: false,
                        latency_ms: 0.0,
                    };
                }
                None => break,
            }
        }

        // Reported host latency/throughput use active network time, so
        // our own pause/throttle waits never poison the pool EWMA.
        let elapsed = active_elapsed_since(started, deliberate_wait);
        let latency_ms = elapsed.as_secs_f64() * 1000.0;
        let bps = body.len() as f64 / elapsed.as_secs_f64().max(0.001);
        AttemptOutcome::Success {
            bytes: Bytes::from(body),
            bps,
            latency_ms,
        }
    }

    /// Try to take one of the (max 2) global hedge slots. A hedge also
    /// needs a free Control permit (see `attempt_with_optional_hedge`):
    /// duplicate traffic stays bounded both by the slot cap and by the
    /// same global concurrency ceiling as primary fetches.
    fn try_acquire_hedge_slot(&self) -> Option<HedgeSlotGuard> {
        if self.hedge_inflight.fetch_add(1, Ordering::SeqCst) < 2 {
            Some(HedgeSlotGuard {
                counter: self.hedge_inflight.clone(),
                armed: true,
            })
        } else {
            self.hedge_inflight.fetch_sub(1, Ordering::SeqCst);
            None
        }
    }

    async fn try_lancache_fallback(
        &self,
        reason_category: &'static str,
    ) -> Result<bool, FetchError> {
        let Some(ref fallback) = self.lancache_fallback else {
            return Ok(false);
        };
        if self.fallback_active.load(Ordering::Acquire) {
            return Ok(true);
        }
        let mut guard = tokio::select! {
            biased;
            _ = self.control.cancel.cancelled() => return Err(FetchError::Cancelled),
            g = self.fallback_gate.lock() => g,
        };
        match &*guard {
            FallbackProgress::Switched => return Ok(true),
            FallbackProgress::Failed(msg) => return Err(FetchError::Transient(msg.clone())),
            FallbackProgress::Untried => {}
        }
        let res = tokio::select! {
            biased;
            _ = self.control.cancel.cancelled() => return Err(FetchError::Cancelled),
            r = fallback.resolve_directory(reason_category) => r,
        };
        match res {
            Ok(resolved) => {
                if let Some(broker) = resolved.token_broker {
                    let mut slot = self.token_broker.write().await;
                    if slot.is_none() {
                        *slot = Some(broker);
                    }
                }
                self.pool
                    .replace_servers(resolved.servers, &resolved.hints)
                    .await;
                self.fallback_active.store(true, Ordering::Release);
                *guard = FallbackProgress::Switched;
                Ok(true)
            }
            Err(FetchError::Cancelled) => Err(FetchError::Cancelled),
            Err(e) => {
                let msg = format!("LAN cache fallback failed: {e}");
                *guard = FallbackProgress::Failed(msg.clone());
                Err(FetchError::Transient(msg))
            }
        }
    }

    /// Run one attempt for the picked primary host, optionally hedging onto
    /// a second host. Returns `(lease, idx, used_token, outcome)` so token
    /// rejection knows the exact suffix that was actually sent.
    async fn attempt_with_optional_hedge(
        &self,
        mut lease1: Lease,
        depot_id: DepotId,
        chunk_id: &ChunkId,
        max_wire_bytes: Option<usize>,
    ) -> (Lease, usize, String, AttemptOutcome) {
        let idx1 = lease1.idx();
        let gen1 = lease1.gen();
        let Some(server1) = self.pool.server(idx1).await else {
            return (
                lease1,
                idx1,
                String::new(),
                AttemptOutcome::Retryable {
                    message: "server pool replaced during pick".to_owned(),
                    retry_after: Some(Duration::ZERO),
                    auth_required: false,
                    not_found: false,
                    fallback_category: None,
                    timed_out: false,
                    latency_ms: 0.0,
                },
            );
        };
        let tok1 = self.cached_token(depot_id.0, &server1.vhost).await;
        let deadline1 = self.pool.attempt_deadline(idx1).await;

        let can_hedge = self.allow_hedging
            && self.control.speed_limit() == 0
            && self.pool.eligible_count(depot_id.0).await >= 2;

        if !can_hedge {
            let outcome = self
                .attempt(
                    &server1,
                    depot_id,
                    chunk_id,
                    &tok1,
                    deadline1,
                    max_wire_bytes,
                )
                .await;
            return (lease1, idx1, tok1, outcome);
        }

        let hedge_delay = self.pool.hedge_delay(idx1).await;
        let tok1_attempt = tok1.clone();
        let fut1 = self.attempt(
            &server1,
            depot_id,
            chunk_id,
            &tok1_attempt,
            deadline1,
            max_wire_bytes,
        );
        tokio::pin!(fut1);

        tokio::select! {
            biased;
            res1 = &mut fut1 => return (lease1, idx1, tok1, res1),
            _ = tokio::time::sleep(hedge_delay) => {}
        }

        let Some(_hedge_guard) = self.try_acquire_hedge_slot() else {
            let res = fut1.await;
            return (lease1, idx1, tok1, res);
        };

        let Some(_hedge_permit) = self.control.try_acquire() else {
            let res = fut1.await;
            return (lease1, idx1, tok1, res);
        };

        let Some(mut lease2) = self.pool.pick_hedge_peer(depot_id.0, idx1).await else {
            let res = fut1.await;
            return (lease1, idx1, tok1, res);
        };
        let idx2 = lease2.idx();
        let gen2 = lease2.gen();

        let Some(server2) = self.pool.server(idx2).await else {
            let res = fut1.await;
            return (lease1, idx1, tok1, res);
        };
        let tok2 = self.cached_token(depot_id.0, &server2.vhost).await;
        let tok2_attempt = tok2.clone();
        let deadline2 = self.pool.attempt_deadline(idx2).await;
        let fut2 = self.attempt(
            &server2,
            depot_id,
            chunk_id,
            &tok2_attempt,
            deadline2,
            max_wire_bytes,
        );
        tokio::pin!(fut2);

        tokio::select! {
            res1 = &mut fut1 => {
                self.pool.release_neutral(idx2, gen2).await;
                lease2.disarm();
                (lease1, idx1, tok1, res1)
            }
            res2 = &mut fut2 => {
                self.pool.release_neutral(idx1, gen1).await;
                lease1.disarm();
                (lease2, idx2, tok2, res2)
            }
        }
    }

    /// Penalize the host that served a chunk whose payload failed
    /// verification (see `Pool::penalize`): the engine calls this after a
    /// decode/checksum failure so the refetch rotates to a different edge
    /// instead of trusting the same one again.
    pub async fn report_host_failure(&self, idx: usize) {
        self.pool.penalize(idx).await;
    }

    /// Fetch raw encrypted chunk bytes using the scored pool, adaptive timeouts,
    /// lazy token minting on 401/403, and end-game hedging.
    pub async fn fetch_chunk_ex(
        &self,
        depot_id: DepotId,
        chunk_id: &ChunkId,
    ) -> Result<Bytes, FetchError> {
        self.fetch_chunk_ex_with_host(depot_id, chunk_id, None)
            .await
            .map(|(bytes, _idx)| bytes)
            .map_err(|err| match err {
                FetchError::BrokerTransient(msg) => FetchError::Transient(msg),
                other => other,
            })
    }

    /// Like `fetch_chunk_ex`, but also returns the pool index of the host
    /// that served the chunk (for post-fetch verification failure reports)
    /// and enforces a hard cap on the response body size (`max_wire_bytes`;
    /// `None` uses `DEFAULT_MAX_CHUNK_WIRE_BYTES`).
    pub async fn fetch_chunk_ex_with_host(
        &self,
        depot_id: DepotId,
        chunk_id: &ChunkId,
        max_wire_bytes: Option<usize>,
    ) -> Result<(Bytes, usize), FetchError> {
        let _permit = self.control.acquire().await?;

        let mut tried: Vec<usize> = Vec::new();
        let mut minted_for_host: HashSet<String> = HashSet::new();
        let mut refreshed_for_host: HashSet<String> = HashSet::new();
        let mut not_found_servers: HashSet<usize> = HashSet::new();
        let mut last_message = String::from("no CDN servers to try");
        // Token-broker outcomes within this fetch, keyed by vhost. The
        // broker contract is `Ok(Some(token))` = granted, `Ok(None)` =
        // definitive negative (no token for this depot/host), `Err(..)` =
        // transient transport/service failure. Only the definitive case
        // may auth-mark the host; a transient failure must not stick, or
        // the next fetch would hit `AllAuthRequired` at `pick` and never
        // consult the broker again. `minted_for_host` bounds the broker
        // to one attempt per (fetch, host) either way.
        let mut transient_broker_for_host: HashMap<String, String> = HashMap::new();
        let mut last_transient_broker_error: Option<String> = None;
        let mut last_auth_diagnostic: Option<String> = None;

        let mut attempt = 0usize;
        let mut lan_probe_failures = 0u32;
        loop {
            let pool_len = self.pool.len().max(1);
            let max_attempts = (pool_len * 2).clamp(3, 16);
            if attempt >= max_attempts {
                break;
            }
            if self.control.is_cancelled() {
                return Err(FetchError::Cancelled);
            }
            let mut pick_wait_remaining = PICK_WAIT_BUDGET;
            let mut lease = loop {
                match self.pool.pick(depot_id.0, &tried).await {
                    Pick::AllAuthRequired => {
                        if let Some(diagnostic) = &last_transient_broker_error {
                            return Err(FetchError::BrokerTransient(diagnostic.clone()));
                        }
                        return Err(FetchError::AuthRequired(match &last_auth_diagnostic {
                            Some(diagnostic) => format!(
                                "all CDN servers require an auth token for depot {}: {}",
                                depot_id.0, diagnostic
                            ),
                            None => format!(
                                "all CDN servers require an auth token for depot {}",
                                depot_id.0
                            ),
                        }));
                    }
                    Pick::Ready { lease } => break lease,
                    Pick::Wait { duration } => {
                        if self.control.is_paused() {
                            tokio::select! {
                                biased;
                                _ = self.control.cancel.cancelled() => return Err(FetchError::Cancelled),
                                _ = self.control.notify.notified() => {}
                                _ = tokio::time::sleep(Duration::from_millis(100)) => {}
                            }
                            continue;
                        }
                        if pick_wait_remaining.is_zero() {
                            let msg = pool_wait_timeout_message(
                                depot_id.0,
                                last_transient_broker_error.as_deref(),
                            );
                            return Err(if last_transient_broker_error.is_some() {
                                FetchError::BrokerTransient(msg)
                            } else {
                                FetchError::Transient(msg)
                            });
                        }
                        let slice = duration.min(pick_wait_remaining);
                        let seg_start = Instant::now();
                        tokio::select! {
                            biased;
                            _ = self.control.cancel.cancelled() => return Err(FetchError::Cancelled),
                            _ = tokio::time::sleep(slice) => {}
                        }
                        if !self.control.is_paused() {
                            pick_wait_remaining =
                                pick_wait_remaining.saturating_sub(seg_start.elapsed());
                        }
                    }
                }
            };
            let idx = lease.idx();

            if attempt > 0 {
                self.retries.fetch_add(1, Ordering::Relaxed);
            }
            if !tried.contains(&idx) {
                tried.push(idx);
            }

            let (returned_lease, used_idx, used_token, outcome) = self
                .attempt_with_optional_hedge(lease, depot_id, chunk_id, max_wire_bytes)
                .await;
            lease = returned_lease;
            let used_gen = lease.gen();

            match outcome {
                AttemptOutcome::Success {
                    bytes,
                    bps,
                    latency_ms,
                } => {
                    self.fetched_chunks.fetch_add(1, Ordering::Relaxed);
                    self.pool
                        .report_success_gen(used_idx, used_gen, bps, latency_ms)
                        .await;
                    self.pool
                        .clear_auth_gen(used_idx, used_gen, depot_id.0)
                        .await;
                    if let Some(srv) = self.pool.server(used_idx).await {
                        self.refresh_counts
                            .lock()
                            .await
                            .remove(&(depot_id.0, srv.vhost));
                    }
                    lease.disarm();
                    return Ok((bytes, used_idx));
                }
                AttemptOutcome::Cancelled => {
                    self.pool
                        .report_failure_gen(
                            used_idx,
                            used_gen,
                            depot_id.0,
                            Some(Duration::from_secs(1)),
                            false,
                        )
                        .await;
                    lease.disarm();
                    return Err(FetchError::Cancelled);
                }
                AttemptOutcome::Retryable {
                    message,
                    retry_after,
                    auth_required,
                    not_found,
                    fallback_category,
                    timed_out,
                    latency_ms,
                } => {
                    attempt += 1;
                    last_message = message;
                    if timed_out && latency_ms > 0.0 {
                        self.pool
                            .record_latency_gen(used_idx, used_gen, latency_ms)
                            .await;
                    }

                    // If we are still on an un-fallen-back LAN cache and it
                    // returns an eligible cache failure, probe briefly once,
                    // then switch the shared pool one-way to public Directory.
                    if self.lancache_fallback.is_some() && used_gen == 0 {
                        // Late cache errors must not count as a 404 or auth denial on directory host 0.
                        if self.fallback_active.load(Ordering::Acquire) {
                            tried.clear();
                            attempt = 1;
                            continue;
                        }
                        if let Some(cat) = fallback_category {
                            lan_probe_failures += 1;
                            if lan_probe_failures >= 2 {
                                self.pool
                                    .report_failure_gen(
                                        used_idx,
                                        used_gen,
                                        depot_id.0,
                                        Some(Duration::ZERO),
                                        false,
                                    )
                                    .await;
                                lease.disarm();
                                if self.try_lancache_fallback(cat).await? {
                                    tried.clear();
                                    not_found_servers.clear();
                                    minted_for_host.clear();
                                    transient_broker_for_host.clear();
                                    last_transient_broker_error = None;
                                    last_auth_diagnostic = None;
                                    attempt = 1;
                                    continue;
                                }
                            } else {
                                self.pool
                                    .report_failure_gen(
                                        used_idx,
                                        used_gen,
                                        depot_id.0,
                                        retry_after.or(Some(Duration::from_millis(120))),
                                        false,
                                    )
                                    .await;
                                lease.disarm();
                                continue;
                            }
                        }
                    }

                    let mut transient_broker_failure = false;
                    let mut refresh_cap_exhausted = false;
                    if auth_required {
                        self.auth_needed.store(true, Ordering::Relaxed);
                        last_auth_diagnostic = Some(last_message.clone());
                        let broker_opt = self.token_broker.read().await.clone();
                        if let Some(broker) = broker_opt {
                            if let Some(server) = self.pool.server(used_idx).await {
                                let cached_now = self
                                    .tokens
                                    .lock()
                                    .await
                                    .get(&(depot_id.0, server.vhost.clone()))
                                    .cloned();
                                let already_rotated_suffix = match cached_now {
                                    Some(ref newer)
                                        if !newer.is_empty() && newer != &used_token =>
                                    {
                                        Some(newer.clone())
                                    }
                                    _ => None,
                                };
                                let is_refresh = !used_token.is_empty();
                                let rotated_by_peer = already_rotated_suffix.is_some();
                                let already_done_stage = if is_refresh {
                                    refreshed_for_host.contains(&server.vhost)
                                } else {
                                    minted_for_host.contains(&server.vhost)
                                };
                                if let Some(diagnostic) =
                                    transient_broker_for_host.get(&server.vhost)
                                {
                                    transient_broker_failure = true;
                                    last_transient_broker_error = Some(diagnostic.clone());
                                    last_auth_diagnostic = Some(diagnostic.clone());
                                } else if already_rotated_suffix.is_some() || !already_done_stage {
                                    let mut token: std::result::Result<Option<String>, String> =
                                        Ok(None);
                                    let mut allowed_call = true;
                                    if let Some(newer) = already_rotated_suffix {
                                        token = Ok(Some(newer));
                                    } else {
                                        if is_refresh {
                                            refreshed_for_host.insert(server.vhost.clone());
                                        } else {
                                            minted_for_host.insert(server.vhost.clone());
                                        }
                                        let allowed_refresh = if is_refresh {
                                            let mut rmap = self.refresh_counts.lock().await;
                                            let cnt = rmap
                                                .entry((depot_id.0, server.vhost.clone()))
                                                .or_insert(0);
                                            if *cnt < MAX_TOKEN_REFRESHES_PER_HOST {
                                                *cnt += 1;
                                                true
                                            } else {
                                                false
                                            }
                                        } else {
                                            true
                                        };
                                        if is_refresh {
                                            // CAS-evict only the exact rejected token from SmartFetcher cache.
                                            let mut tmap = self.tokens.lock().await;
                                            if tmap
                                                .get(&(depot_id.0, server.vhost.clone()))
                                                .map(|s| s.as_str())
                                                == Some(used_token.as_str())
                                            {
                                                tmap.remove(&(depot_id.0, server.vhost.clone()));
                                            }
                                        }
                                        if !allowed_refresh {
                                            allowed_call = false;
                                            refresh_cap_exhausted = true;
                                            last_auth_diagnostic = Some(format!(
                                                "{}; persistent early token rejection on {}",
                                                last_message, server.vhost
                                            ));
                                        } else {
                                            let broker_fut = async {
                                                if is_refresh {
                                                    broker
                                                        .refresh_token(
                                                            self.app_id,
                                                            depot_id.0,
                                                            &server.vhost,
                                                            &used_token,
                                                        )
                                                        .await
                                                } else {
                                                    broker
                                                        .get_token(
                                                            self.app_id,
                                                            depot_id.0,
                                                            &server.vhost,
                                                        )
                                                        .await
                                                }
                                            };
                                            token = tokio::select! {
                                                biased;
                                                _ = self.control.cancel.cancelled() => return Err(FetchError::Cancelled),
                                                token = tokio::time::timeout(Duration::from_secs(60), broker_fut) =>
                                                    token.unwrap_or_else(|_| Err("CDN token broker timed out".to_owned())),
                                            };
                                        }
                                    }
                                    if allowed_call {
                                        if let Err(broker_error) = &token {
                                            if broker_error == "cancelled" {
                                                return Err(FetchError::Cancelled);
                                            }
                                            if is_config_broker_error(broker_error) {
                                                self.pool
                                                    .report_failure_gen(
                                                        used_idx,
                                                        used_gen,
                                                        depot_id.0,
                                                        Some(Duration::ZERO),
                                                        false,
                                                    )
                                                    .await;
                                                lease.disarm();
                                                return Err(FetchError::NetConfig(
                                                    broker_error
                                                        .trim_start_matches(CONFIG_ERROR_PREFIX)
                                                        .to_owned(),
                                                ));
                                            }
                                            let diagnostic = format!(
                                                "{}; CDN token broker failed for {}: {}",
                                                last_message, server.vhost, broker_error
                                            );
                                            transient_broker_for_host
                                                .insert(server.vhost.clone(), diagnostic.clone());
                                            last_transient_broker_error = Some(diagnostic.clone());
                                            last_auth_diagnostic = Some(diagnostic);
                                            transient_broker_failure = true;
                                        } else if matches!(&token, Ok(None))
                                            || matches!(&token, Ok(Some(suffix)) if suffix.is_empty())
                                        {
                                            last_auth_diagnostic = Some(format!(
                                                "{}; token broker returned no token for {}",
                                                last_message, server.vhost
                                            ));
                                        }
                                        if let Ok(Some(suffix)) = token {
                                            if !suffix.is_empty() {
                                                if is_refresh && !rotated_by_peer {
                                                    self.auth_recovery_count
                                                        .fetch_add(1, Ordering::Relaxed);
                                                }
                                                self.tokens.lock().await.insert(
                                                    (depot_id.0, server.vhost.clone()),
                                                    suffix.clone(),
                                                );
                                                self.retries.fetch_add(1, Ordering::Relaxed);
                                                let dl = self.pool.attempt_deadline(used_idx).await;
                                                match self
                                                    .attempt(
                                                        &server,
                                                        depot_id,
                                                        chunk_id,
                                                        &suffix,
                                                        dl,
                                                        max_wire_bytes,
                                                    )
                                                    .await
                                                {
                                                    AttemptOutcome::Success {
                                                        bytes,
                                                        bps,
                                                        latency_ms,
                                                    } => {
                                                        self.fetched_chunks
                                                            .fetch_add(1, Ordering::Relaxed);
                                                        self.pool
                                                            .report_success_gen(
                                                                used_idx, used_gen, bps, latency_ms,
                                                            )
                                                            .await;
                                                        self.pool
                                                            .clear_auth_gen(
                                                                used_idx, used_gen, depot_id.0,
                                                            )
                                                            .await;
                                                        self.refresh_counts.lock().await.remove(&(
                                                            depot_id.0,
                                                            server.vhost.clone(),
                                                        ));
                                                        lease.disarm();
                                                        return Ok((bytes, used_idx));
                                                    }
                                                    AttemptOutcome::Cancelled => {
                                                        self.pool
                                                            .report_failure_gen(
                                                                used_idx,
                                                                used_gen,
                                                                depot_id.0,
                                                                Some(Duration::from_secs(1)),
                                                                false,
                                                            )
                                                            .await;
                                                        lease.disarm();
                                                        return Err(FetchError::Cancelled);
                                                    }
                                                    AttemptOutcome::Retryable {
                                                        message: m2,
                                                        retry_after: ra2,
                                                        auth_required: auth2,
                                                        not_found: nf2,
                                                        fallback_category: _,
                                                        timed_out: to2,
                                                        latency_ms: lat2,
                                                    } => {
                                                        last_message = m2;
                                                        if to2 && lat2 > 0.0 {
                                                            self.pool
                                                                .record_latency_gen(
                                                                    used_idx, used_gen, lat2,
                                                                )
                                                                .await;
                                                        }
                                                        if nf2 {
                                                            not_found_servers.insert(used_idx);
                                                        }
                                                        let can_still_refresh = auth2
                                                            && !is_refresh
                                                            && !refreshed_for_host
                                                                .contains(&server.vhost);
                                                        let (eff_cooldown, eff_auth) =
                                                            if can_still_refresh {
                                                                (Some(Duration::ZERO), false)
                                                            } else {
                                                                (ra2, auth2)
                                                            };
                                                        self.pool
                                                            .report_failure_gen(
                                                                used_idx,
                                                                used_gen,
                                                                depot_id.0,
                                                                eff_cooldown,
                                                                eff_auth,
                                                            )
                                                            .await;
                                                        lease.disarm();
                                                        continue;
                                                    }
                                                }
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
                    let effective_retry_after = if transient_broker_failure {
                        retry_after.or(Some(Duration::ZERO))
                    } else {
                        retry_after
                    };
                    self.pool
                        .report_failure_gen(
                            used_idx,
                            used_gen,
                            depot_id.0,
                            effective_retry_after,
                            (auth_required || refresh_cap_exhausted) && !transient_broker_failure,
                        )
                        .await;
                    lease.disarm();
                    let cur_pool_len = self.pool.len().max(1);
                    if not_found && not_found_servers.len() >= cur_pool_len {
                        return Err(FetchError::NotFound(format!(
                            "chunk {chunk_id} returned 404 on all {cur_pool_len} server(s)"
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
        Err(match last_transient_broker_error {
            Some(msg) => FetchError::BrokerTransient(msg),
            None => FetchError::Transient(last_message),
        })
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

    #[test]
    fn control_new_with_speed_limit_stores_initial_cap_and_default_unlimited() {
        // The initial cap must be configured at construction (before any
        // network read can race a later stdin command). `Control::new`
        // keeps its historical unlimited default for backwards compat —
        // and stays *uninitialized*, while the explicit constructor and
        // any `set_speed_limit` call mark the cap initialized (the
        // engine then treats the Control value as authoritative).
        assert_eq!(Control::new(4).speed_limit(), 0);
        assert!(!Control::new(4).speed_limit_initialized());
        assert_eq!(
            Control::new_with_speed_limit(4, 262_144).speed_limit(),
            262_144
        );
        assert!(Control::new_with_speed_limit(4, 262_144).speed_limit_initialized());
        assert_eq!(Control::new_with_speed_limit(4, 0).speed_limit(), 0);
        assert!(Control::new_with_speed_limit(4, 0).speed_limit_initialized());
        assert_eq!(Control::new_with_speed_limit(4, 9).limit(), 4);

        let preset = Control::new(4);
        assert!(!preset.speed_limit_initialized());
        preset.set_speed_limit(1234);
        assert!(preset.speed_limit_initialized());
        assert_eq!(preset.speed_limit(), 1234);
    }

    #[tokio::test]
    async fn try_acquire_respects_limit_pause_and_releases() {
        // Hedged duplicates take permits through this path: it must
        // count against the same global ceiling, refuse while paused
        // or at the limit, and release exactly once on drop.
        let control = Control::new(1);
        let p1 = control.try_acquire().expect("first slot free");
        assert_eq!(control.active_count(), 1);
        assert!(
            control.try_acquire().is_none(),
            "second acquire must refuse at cap=1"
        );
        drop(p1);
        assert_eq!(control.active_count(), 0);
        let p2 = control.try_acquire().expect("slot freed on drop");
        drop(p2);

        control.set_paused(true);
        assert!(control.try_acquire().is_none(), "paused must refuse");
        control.set_paused(false);
        let p3 = control.try_acquire().expect("resumed slot free");
        drop(p3);

        control.cancel();
        assert!(control.try_acquire().is_none(), "cancelled must refuse");
    }

    #[test]
    fn initialize_speed_limit_if_unset_sets_once_and_never_overwrites_live_setter() {
        // Sequential contract of the atomic startup primitive.
        let control = Control::new(4);
        assert_eq!(control.initialize_speed_limit_if_unset(262_144), 262_144);
        assert!(control.speed_limit_initialized());
        assert_eq!(control.speed_limit(), 262_144);
        // Second initialization observes the first, never overwrites.
        assert_eq!(control.initialize_speed_limit_if_unset(1), 262_144);
        assert_eq!(control.speed_limit(), 262_144);
        // A live setter always wins afterwards (including explicit 0).
        control.set_speed_limit(0);
        assert_eq!(control.speed_limit(), 0);
        assert_eq!(control.initialize_speed_limit_if_unset(262_144), 0);
        assert_eq!(control.speed_limit(), 0);

        // Constructor-initialized Control: startup init is a no-op read.
        let preset = Control::new_with_speed_limit(4, 999);
        assert_eq!(preset.initialize_speed_limit_if_unset(262_144), 999);
        assert_eq!(preset.speed_limit(), 999);
    }

    #[test]
    fn initialize_if_unset_racing_live_setter_never_overwrites_the_setter() {
        // Deterministic interleaving (not probabilistic stress): hold
        // the bucket lock, launch startup initialization against it
        // (it blocks on the SAME lock `set_speed_limit` takes), signal
        // readiness, then release and issue the live set(0). Whichever
        // side takes the lock first, the final effective cap MUST be
        // the live setter's 0 — initialization either observes it or
        // is overwritten by it, never the reverse.
        use std::sync::mpsc::channel;

        let control = Control::new(4);
        let guard = control.bucket.lock().unwrap();
        let (ready_tx, ready_rx) = channel::<()>();
        let (result_tx, result_rx) = channel::<u64>();
        let init_thread = {
            let control = control.clone();
            std::thread::spawn(move || {
                let _ = ready_tx.send(());
                let effective = control.initialize_speed_limit_if_unset(262_144);
                let _ = result_tx.send(effective);
            })
        };
        ready_rx.recv().unwrap();
        // Give the init thread its chance to block on the held lock.
        std::thread::sleep(Duration::from_millis(50));
        drop(guard);
        control.set_speed_limit(0);
        let init_returned = result_rx.recv_timeout(Duration::from_secs(5)).unwrap();
        init_thread.join().unwrap();
        assert!(
            init_returned == 0 || init_returned == 262_144,
            "init must return either the setter's value or its own pre-setter value: {init_returned}"
        );
        assert_eq!(
            control.speed_limit(),
            0,
            "live setter was overwritten by startup initialization"
        );
        assert!(control.speed_limit_initialized());
    }

    #[test]
    fn active_elapsed_excludes_deliberate_waits() {
        let started = Instant::now();
        std::thread::sleep(Duration::from_millis(30));
        // Simulate 25ms of deliberate throttle/pause wait inside a
        // ~30ms wall window: active time must drop accordingly.
        let active = active_elapsed_since(started, Duration::from_millis(25));
        assert!(
            active < Duration::from_millis(25),
            "deliberate wait was not excluded: {active:?}"
        );
        // Saturating: deliberate >= wall never goes negative.
        assert_eq!(
            active_elapsed_since(started, Duration::from_secs(60)),
            Duration::ZERO
        );
    }

    #[tokio::test]
    async fn throttle_is_global_across_concurrent_callers() {
        // One bucket shared by every caller (job-global across depots,
        // files, and server-rotation retries): two concurrent 100_000-byte
        // pieces at 100_000 B/s must take ~2s together, not ~1s each in
        // parallel (which a per-call/per-file limiter would allow).
        let control = Control::new(4);
        control.set_speed_limit(100_000);
        let t0 = Instant::now();
        let c1 = control.clone();
        let c2 = control.clone();
        let (r1, r2) = tokio::join!(async move { c1.throttle(100_000).await }, async move {
            c2.throttle(100_000).await
        },);
        r1.unwrap();
        r2.unwrap();
        let elapsed = t0.elapsed();
        assert!(
            elapsed >= Duration::from_millis(1400),
            "concurrent throttles did not share one global bucket: {elapsed:?}"
        );
        assert!(
            elapsed < Duration::from_secs(5),
            "shared throttle wildly over-delayed: {elapsed:?}"
        );
    }

    #[tokio::test]
    async fn throttle_blocks_while_paused_and_resumes() {
        // Pause must hold an in-flight throttled transfer (not just gate
        // new chunk acquisitions) until resume.
        let control = Control::new(4);
        control.set_speed_limit(1_000_000);
        control.set_paused(true);
        let c = control.clone();
        let mut waiter = tokio::spawn(async move { c.throttle(10_000).await });
        assert!(
            tokio::time::timeout(Duration::from_millis(200), &mut waiter)
                .await
                .is_err(),
            "throttle returned while paused"
        );
        control.set_paused(false);
        let res = tokio::time::timeout(Duration::from_secs(2), waiter)
            .await
            .expect("throttle must finish promptly after resume")
            .unwrap();
        res.unwrap();
    }

    #[tokio::test]
    async fn throttle_cancellation_interrupts_wait_promptly() {
        let control = Control::new(4);
        control.set_speed_limit(50_000);
        let c = control.clone();
        let waiter = tokio::spawn(async move { c.throttle(1_000_000).await });
        tokio::time::sleep(Duration::from_millis(100)).await;
        control.cancel();
        let res = tokio::time::timeout(Duration::from_secs(2), waiter)
            .await
            .expect("cancelled throttle must return promptly")
            .unwrap();
        assert!(
            matches!(res, Err(FetchError::Cancelled)),
            "expected Cancelled, got {res:?}"
        );
    }

    #[tokio::test]
    async fn throttle_zero_speed_limit_is_unlimited_override() {
        // 0 clears a previously configured cap immediately (resume
        // explicit-override semantics): even a huge piece passes at once.
        let control = Control::new(4);
        control.set_speed_limit(10_000);
        control.set_speed_limit(0);
        let t0 = Instant::now();
        control.throttle(10_000_000).await.unwrap();
        assert!(
            t0.elapsed() < Duration::from_millis(200),
            "zero override must be unlimited: {:?}",
            t0.elapsed()
        );
    }

    #[tokio::test]
    async fn pool_prefers_faster_server_by_ewma() {
        let control = Control::new(8);
        let s_slow = Server::parse_explicit("http://slow.example:80").unwrap();
        let s_fast = Server::parse_explicit("http://fast.example:80").unwrap();
        let pool = Pool::new(vec![s_slow, s_fast], control);

        // Leases must stay alive until their report calls: dropping one
        // releases the in-flight slot (by design — see Lease::drop).
        let mut lease0 = match pool.pick(480, &[]).await {
            Pick::Ready { lease } => lease,
            _ => panic!("expected ready"),
        };
        let p0 = lease0.idx();
        let mut lease1 = match pool.pick(480, &[]).await {
            Pick::Ready { lease } => lease,
            _ => panic!("expected ready"),
        };
        let p1 = lease1.idx();
        assert_ne!(p0, p1);
        pool.report_success(p0, 500_000.0, 200.0).await;
        lease0.disarm();
        pool.report_success(p1, 50_000_000.0, 20.0).await;
        lease1.disarm();

        let mut lease2 = match pool.pick(480, &[]).await {
            Pick::Ready { lease } => lease,
            _ => panic!("expected ready"),
        };
        assert_eq!(lease2.idx(), p1);
        pool.report_success(p1, 50_000_000.0, 20.0).await;
        lease2.disarm();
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
    async fn lease_drop_releases_in_flight_slot() {
        // Regression: a chunk future dropped mid-flight (sibling file task
        // failed) must release its pool slot via Lease::drop instead of
        // leaking in_flight until every host saturates and sibling depots
        // spin in Pick::Wait forever.
        let control = Control::new(4);
        let s0 = Server::parse_explicit("http://s0.example:80").unwrap();
        let pool = Pool::new(vec![s0], control);

        let lease = match pool.pick(480, &[]).await {
            Pick::Ready { lease } => lease,
            _ => panic!("expected ready"),
        };
        assert_eq!(lease.idx(), 0);
        {
            let inner = pool.inner.lock().await;
            assert_eq!(inner.states[0].in_flight, 1);
        }
        drop(lease);
        {
            let inner = pool.inner.lock().await;
            assert_eq!(inner.states[0].in_flight, 0);
        }
    }

    #[tokio::test]
    async fn auth_mark_expires_after_ttl() {
        // A 403 during a transient CM outage marks (host, depot) auth; the
        // mark must expire so the depot is not bricked on that host for the
        // whole job when the broker later recovers.
        let control = Control::new(4);
        let s0 = Server::parse_explicit("http://s0.example:80").unwrap();
        let pool = Pool::new(vec![s0], control);

        pool.report_failure(0, 100, None, true).await;
        assert!(matches!(pool.pick(100, &[]).await, Pick::AllAuthRequired));

        {
            let mut inner = pool.inner.lock().await;
            inner.states[0]
                .auth_depots
                .insert(100, Instant::now() - Duration::from_secs(1));
        }
        assert!(matches!(pool.pick(100, &[]).await, Pick::Ready { .. }));
    }

    #[tokio::test]
    async fn report_failure_never_shortens_active_shared_cooldown() {
        // Regression: the transient token-broker path reports a zero
        // cooldown ("no new cooldown") when the CDN gave no Retry-After.
        // That must not shorten a cooldown a concurrent fetch already set
        // on the shared host state, and must not auth-mark the host.
        let control = Control::new(4);
        let s0 = Server::parse_explicit("http://s0.example:80").unwrap();
        let pool = Pool::new(vec![s0], control);

        // Concurrent fetch sets a long explicit backoff.
        pool.report_failure(0, 100, Some(Duration::from_secs(30)), false)
            .await;
        // Transient-broker-style report: zero cooldown, not auth-required.
        pool.report_failure(0, 100, Some(Duration::ZERO), false)
            .await;

        {
            let inner = pool.inner.lock().await;
            let st = &inner.states[0];
            assert!(
                st.auth_depots.is_empty(),
                "transient broker failure must not auth-mark the host"
            );
            let remaining = st
                .cooldown_until
                .expect("cooldown retained")
                .saturating_duration_since(Instant::now());
            assert!(
                remaining > Duration::from_secs(25),
                "zero cooldown shortened the active shared cooldown: {remaining:?}"
            );
        }
        // Host is cooling down (Wait), neither ready nor auth-blocked.
        assert!(matches!(
            pool.pick(100, &[]).await,
            Pick::Wait { duration } if duration > Duration::from_secs(25)
        ));

        // An explicit longer backoff still extends the cooldown.
        pool.report_failure(0, 100, Some(Duration::from_secs(60)), false)
            .await;
        let inner = pool.inner.lock().await;
        let remaining = inner.states[0]
            .cooldown_until
            .expect("cooldown extended")
            .saturating_duration_since(Instant::now());
        assert!(
            remaining > Duration::from_secs(50),
            "explicit longer cooldown did not extend: {remaining:?}"
        );
    }

    #[test]
    fn pool_wait_timeout_message_retains_broker_diagnostic() {
        assert_eq!(
            pool_wait_timeout_message(731, Some("HTTP 403 from h; CDN token broker failed: boom")),
            "timed out waiting for an available CDN server for depot 731: \
             HTTP 403 from h; CDN token broker failed: boom"
        );
        assert_eq!(
            pool_wait_timeout_message(731, None),
            "timed out waiting for an available CDN server for depot 731"
        );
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
            Pick::Ready { lease } => lease.idx(),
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

    #[tokio::test]
    async fn hedge_winner_lease_stays_armed_for_peer_on_drop() {
        // When fut2 (hedge peer) finishes before fut1 in attempt_with_optional_hedge,
        // the returned Lease must remain armed for `idx2` so dropping/cancelling during
        // subsequent token minting releases `idx2`'s in_flight slot instead of leaking it.
        use wiremock::matchers::{method, path_regex};
        use wiremock::{Mock, MockServer, ResponseTemplate};

        let slow = MockServer::start().await;
        let fast = MockServer::start().await;
        Mock::given(method("GET"))
            .and(path_regex(r"^/depot/480/chunk/.*$"))
            .respond_with(ResponseTemplate::new(200).set_delay(Duration::from_secs(5)))
            .mount(&slow)
            .await;
        Mock::given(method("GET"))
            .and(path_regex(r"^/depot/480/chunk/.*$"))
            .respond_with(ResponseTemplate::new(403))
            .mount(&fast)
            .await;

        let s_slow = Server::parse_explicit(&format!("http://{}", slow.address())).unwrap();
        let s_fast = Server::parse_explicit(&format!("http://{}", fast.address())).unwrap();
        let control = Control::new(4);
        let client = build_client(None).unwrap();
        let fetcher = SmartFetcher::new(client, vec![s_slow, s_fast], 480, control);
        // Teach pool: idx 0 has a 200ms latency sample (1s hedge delay) while
        // server 0 stalls 5s and server 1 replies 403 immediately.
        let _ = fetcher.pool.pick(480, &[]).await;
        fetcher.pool.report_success(0, 500_000.0, 200.0).await;
        let lease1 = match fetcher.pool.pick(480, &[]).await {
            Pick::Ready { lease } => lease,
            _ => panic!("expected ready"),
        };
        let chunk = ChunkId([0xABu8; 20]);
        let (returned_lease, used_idx, _tok, _outcome) = fetcher
            .attempt_with_optional_hedge(lease1, DepotId(480), &chunk, None)
            .await;
        // idx 1 (fast) won first -> returned_lease must track idx 1 cleanly.
        assert_eq!(used_idx, 1);
        assert_eq!(returned_lease.idx(), 1);
        drop(returned_lease);
        tokio::task::yield_now().await;
        tokio::time::sleep(Duration::from_millis(20)).await;
        let inner = fetcher.pool.inner.lock().await;
        assert_eq!(inner.states[0].in_flight, 0);
        assert_eq!(inner.states[1].in_flight, 0);
        assert_eq!(fetcher.hedge_inflight.load(Ordering::SeqCst), 0);
    }

    /// Hand-rolled loopback HTTP server streaming one fixed body on a
    /// `(delay_before_piece, piece)` schedule, for deterministic
    /// streamed-transfer tests with shortened deadline policies.
    async fn spawn_timed_server(
        schedule: Vec<(Duration, Vec<u8>)>,
    ) -> (String, tokio::task::JoinHandle<()>) {
        use tokio::io::{AsyncReadExt, AsyncWriteExt};
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let total: usize = schedule.iter().map(|(_, p)| p.len()).sum();
        let handle = tokio::spawn(async move {
            let Ok((mut sock, _)) = listener.accept().await else {
                return;
            };
            // Read the request headers (until the blank line).
            let mut buf = Vec::new();
            let mut chunk = [0u8; 1024];
            while !bytes_window_contains(&buf, b"\r\n\r\n") {
                match sock.read(&mut chunk).await {
                    Ok(0) | Err(_) => return,
                    Ok(n) => buf.extend_from_slice(&chunk[..n]),
                }
            }
            let head =
                format!("HTTP/1.1 200 OK\r\nContent-Length: {total}\r\nConnection: close\r\n\r\n");
            if sock.write_all(head.as_bytes()).await.is_err() {
                return;
            }
            let _ = sock.flush().await;
            for (delay, piece) in &schedule {
                tokio::time::sleep(*delay).await;
                if sock.write_all(piece).await.is_err() {
                    return;
                }
                let _ = sock.flush().await;
            }
            let _ = sock.shutdown().await;
        });
        (format!("http://{addr}"), handle)
    }

    fn bytes_window_contains(haystack: &[u8], needle: &[u8]) -> bool {
        haystack.windows(needle.len()).any(|w| w == needle)
    }

    #[tokio::test(flavor = "multi_thread")]
    async fn paused_body_transfer_does_not_expire_body_deadline() {
        // Regression: a deliberate pause longer than the body deadline
        // must not fail a healthy in-flight transfer when resumed — the
        // deadline governs active network time, excluding pause (and
        // throttle) waits. The drip server takes ~240ms of active time;
        // the pause adds 1200ms of wall time against a 600ms deadline.
        let pieces = [vec![b'a'; 4096], vec![b'b'; 4096], vec![b'c'; 4096]];
        let (url, server_task) = spawn_timed_server(vec![
            (Duration::ZERO, pieces[0].clone()),
            (Duration::from_millis(80), pieces[1].clone()),
            (Duration::from_millis(80), pieces[2].clone()),
        ])
        .await;
        let control = Control::new(1);
        let server = Server::parse_explicit(&url).unwrap();
        let fetcher = Arc::new(SmartFetcher::new(
            build_client(None).unwrap(),
            vec![server],
            480,
            control.clone(),
        ));
        let server0 = fetcher.pool.server(0).await.unwrap();
        let chunk = ChunkId([7u8; 20]);
        let attempt_task = {
            let fetcher = fetcher.clone();
            tokio::spawn(async move {
                fetcher
                    .attempt(
                        &server0,
                        DepotId(731),
                        &chunk,
                        "",
                        Duration::from_millis(600),
                        None,
                    )
                    .await
            })
        };
        tokio::time::sleep(Duration::from_millis(120)).await;
        control.set_paused(true);
        tokio::time::sleep(Duration::from_millis(1200)).await;
        control.set_paused(false);
        let outcome = tokio::time::timeout(Duration::from_secs(5), attempt_task)
            .await
            .expect("attempt must finish after resume")
            .unwrap();
        let _ = server_task.await;
        match outcome {
            AttemptOutcome::Success { bytes, .. } => {
                let expected: Vec<u8> = pieces.concat();
                assert_eq!(&bytes[..], &expected[..]);
            }
            AttemptOutcome::Retryable { message, .. } => {
                panic!("paused healthy transfer must not time out: {message}")
            }
            AttemptOutcome::Cancelled => panic!("paused transfer must not be cancelled"),
        }
    }

    fn spawn_attempt(
        control: &Arc<Control>,
        url: &str,
        deadline: Duration,
    ) -> tokio::task::JoinHandle<AttemptOutcome> {
        let server = Server::parse_explicit(url).unwrap();
        let fetcher = Arc::new(SmartFetcher::new(
            build_client(None).unwrap(),
            vec![server],
            480,
            control.clone(),
        ));
        tokio::spawn(async move {
            let server0 = fetcher.pool.server(0).await.unwrap();
            let chunk = ChunkId([7u8; 20]);
            fetcher
                .attempt(&server0, DepotId(731), &chunk, "", deadline, None)
                .await
        })
    }

    #[tokio::test(flavor = "multi_thread")]
    async fn delayed_frame_times_out_at_fixed_budget_despite_tiny_cap() {
        // Network stall budgets are INDEPENDENT of the bandwidth cap:
        // with a 1 B/s cap configured before the attempt, a frame
        // arriving after 500ms must still refuse at the fixed 300ms
        // active budget — the cap must not stretch it (previously the
        // capped piece timeout was 60s and the active trickle budget
        // scaled with 1/rate, permitting hours-long holds).
        let (url, server_task) =
            spawn_timed_server(vec![(Duration::from_millis(500), vec![b'x'; 4096])]).await;
        let control = Control::new_with_speed_limit(1, 1);
        let t0 = Instant::now();
        let task = spawn_attempt(&control, &url, Duration::from_millis(300));
        let outcome = tokio::time::timeout(Duration::from_secs(3), task)
            .await
            .expect("attempt must refuse bounded by the fixed network budget")
            .unwrap();
        let elapsed = t0.elapsed();
        let _ = tokio::time::timeout(Duration::from_secs(2), server_task).await;
        match outcome {
            AttemptOutcome::Retryable { timed_out, .. } => {
                assert!(timed_out, "delayed frame must be a stall timeout");
            }
            AttemptOutcome::Success { .. } => {
                panic!("cap stretched the frame budget: delayed frame accepted after {elapsed:?}")
            }
            AttemptOutcome::Cancelled => panic!("must not be cancelled"),
        }
        assert!(
            elapsed < Duration::from_millis(1500),
            "stall refusal was not bounded near the fixed budget: {elapsed:?}"
        );
    }

    #[tokio::test(flavor = "multi_thread")]
    async fn live_cap_set_while_waiting_frame_keeps_same_fixed_budget() {
        // Unlimited -> tiny cap applied live while waiting for a frame:
        // the outcome must be the SAME fixed-budget stall refusal, not
        // a longer budget because a cap now exists.
        let (url, server_task) =
            spawn_timed_server(vec![(Duration::from_millis(500), vec![b'x'; 4096])]).await;
        let control = Control::new(1);
        let t0 = Instant::now();
        let task = spawn_attempt(&control, &url, Duration::from_millis(300));
        tokio::time::sleep(Duration::from_millis(100)).await;
        control.set_speed_limit(1);
        let outcome = tokio::time::timeout(Duration::from_secs(3), task)
            .await
            .expect("attempt must refuse at the same fixed budget")
            .unwrap();
        let elapsed = t0.elapsed();
        let _ = tokio::time::timeout(Duration::from_secs(2), server_task).await;
        match outcome {
            AttemptOutcome::Retryable { timed_out, .. } => {
                assert!(timed_out, "delayed frame must be a stall timeout");
            }
            AttemptOutcome::Success { .. } => {
                panic!("live cap stretched the frame budget after {elapsed:?}")
            }
            AttemptOutcome::Cancelled => panic!("must not be cancelled"),
        }
        assert!(
            elapsed < Duration::from_millis(1500),
            "refusal not bounded: {elapsed:?}"
        );
    }

    #[tokio::test(flavor = "multi_thread")]
    async fn healthy_self_throttled_transfer_succeeds_beyond_wall_deadline() {
        // The inverse invariant: a healthy fast server whose transfer
        // is slowed ONLY by our own throttle (4096 B/s, ~3s wall for
        // 12 KiB) against a 400ms active deadline must SUCCEED — the
        // fixed network budget excludes throttle waits, so no false
        // timeout, and no cap-derived extension is needed for that.
        let pieces = [vec![b'a'; 4096], vec![b'b'; 4096], vec![b'c'; 4096]];
        let expected: Vec<u8> = pieces.concat();
        let (url, server_task) =
            spawn_timed_server(pieces.into_iter().map(|p| (Duration::ZERO, p)).collect()).await;
        let control = Control::new_with_speed_limit(1, 4096);
        let t0 = Instant::now();
        let task = spawn_attempt(&control, &url, Duration::from_millis(400));
        let outcome = tokio::time::timeout(Duration::from_secs(15), task)
            .await
            .expect("healthy throttled transfer must succeed")
            .unwrap();
        let elapsed = t0.elapsed();
        let _ = tokio::time::timeout(Duration::from_secs(2), server_task).await;
        match outcome {
            AttemptOutcome::Success { bytes, .. } => {
                assert_eq!(&bytes[..], &expected[..]);
            }
            AttemptOutcome::Retryable { message, .. } => {
                panic!("self-throttled healthy transfer falsely timed out: {message}")
            }
            AttemptOutcome::Cancelled => panic!("must not be cancelled"),
        }
        assert!(
            elapsed >= Duration::from_millis(1200),
            "throttle did not actually pace the transfer: {elapsed:?}"
        );
        assert!(
            elapsed < Duration::from_secs(12),
            "throttled transfer wildly over-delayed: {elapsed:?}"
        );
    }

    #[tokio::test]
    async fn hedge_never_exceeds_global_cap_of_one() {
        // Regression: a hedged duplicate must take its own Control
        // permit. Under a global cap of 1 the primary already holds the
        // only slot, so no hedge may start — the slow primary must win
        // at ~3s instead of being rescued at the ~1.5s hedge delay, and
        // the observed active count must never exceed 1.
        use wiremock::matchers::{method, path_regex};
        use wiremock::{Mock, MockServer, ResponseTemplate};

        let slow = MockServer::start().await;
        let fast = MockServer::start().await;
        Mock::given(method("GET"))
            .and(path_regex(r"^/depot/731/chunk/.*$"))
            .respond_with(
                ResponseTemplate::new(200)
                    .set_body_bytes(vec![b'x'; 4096])
                    .set_delay(Duration::from_secs(3)),
            )
            .mount(&slow)
            .await;
        Mock::given(method("GET"))
            .and(path_regex(r"^/depot/731/chunk/.*$"))
            .respond_with(ResponseTemplate::new(200).set_body_bytes(vec![b'x'; 4096]))
            .mount(&fast)
            .await;

        let control = Control::new(1);
        let fetcher = SmartFetcher::new(
            build_client(None).unwrap(),
            vec![
                Server::parse_explicit(&format!("http://{}", slow.address())).unwrap(),
                Server::parse_explicit(&format!("http://{}", fast.address())).unwrap(),
            ],
            480,
            control.clone(),
        );
        let max_active = Arc::new(AtomicUsize::new(0));
        let done = Arc::new(AtomicBool::new(false));
        let sampler = {
            let control = control.clone();
            let max_active = max_active.clone();
            let done = done.clone();
            tokio::spawn(async move {
                while !done.load(Ordering::SeqCst) {
                    max_active.fetch_max(control.active_count(), Ordering::SeqCst);
                    tokio::time::sleep(Duration::from_millis(10)).await;
                }
            })
        };
        let t0 = Instant::now();
        let res = fetcher
            .fetch_chunk_ex(DepotId(731), &ChunkId([3u8; 20]))
            .await;
        let elapsed = t0.elapsed();
        done.store(true, Ordering::SeqCst);
        let _ = sampler.await;
        let bytes = res.expect("primary must eventually succeed");
        assert_eq!(bytes.len(), 4096);
        assert!(
            elapsed >= Duration::from_millis(2500),
            "hedge rescued the transfer despite cap=1: {elapsed:?}"
        );
        assert_eq!(
            max_active.load(Ordering::SeqCst),
            1,
            "global concurrency cap=1 was exceeded"
        );
        assert_eq!(control.active_count(), 0, "permit leaked after fetch");
    }

    #[test]
    fn build_client_accepts_normalized_proxies_and_rejects_bad_without_secret_leak() {
        assert!(build_client(Some("http://127.0.0.1:8080/")).is_ok());
        assert!(build_client(Some("socks5h://user:p%40ss@[::1]:1080/")).is_ok());
        assert!(build_client(Some("https://user:topsecret@proxy.example:8443/")).is_ok());

        for bad in [
            "http://user:topsecret@127.0.0.1:0",
            "ftp://user:topsecret@127.0.0.1:2121",
            "http://user:topsecret@127.0.0.1:8080/extra",
        ] {
            let err = build_client(Some(bad)).unwrap_err();
            let msg = err.to_string();
            assert!(!msg.contains("topsecret"), "credential leaked in {msg}");
            assert!(!msg.contains("user"), "username leaked in {msg}");
        }
    }
}
