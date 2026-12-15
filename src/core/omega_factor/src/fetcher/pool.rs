use std::collections::HashMap;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

use tokio::sync::Mutex;

use crate::cdn::{HostHint, Server};

use super::control::Control;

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
pub(super) const AUTH_MARK_TTL: Duration = Duration::from_secs(180);
/// Total budget for waiting on an available host (`Pick::Wait`) within one
/// chunk fetch. Cooldowns cap at 30s, so this comfortably covers rotation
/// while guaranteeing a wedged pool fails the chunk instead of hanging.
pub(super) const PICK_WAIT_BUDGET: Duration = Duration::from_secs(120);
/// Maximum consecutive token refreshes for one `(depot, host)` without an
/// intervening HTTP 200 success (bounds persistent rejection of fresh tokens).
pub(super) const MAX_TOKEN_REFRESHES_PER_HOST: u32 = 2;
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

pub(super) enum Pick {
    Ready { lease: Lease },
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

    pub async fn server_stats(&self) -> Vec<ServerStats> {
        let inner = self.inner.lock().await;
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

    #[cfg(test)]
    pub(super) async fn in_flight(&self, idx: usize) -> usize {
        self.inner.lock().await.states[idx].in_flight
    }

    pub(super) fn per_host_cap(&self, _eligible_n: usize) -> usize {
        let global = self.control.limit().max(1);
        ((global * 3).div_ceil(4)).max(8)
    }

    pub(super) async fn pick(&self, depot_id: u32, exclude: &[usize]) -> Pick {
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
    pub(super) async fn pick_hedge_peer(&self, depot_id: u32, primary_idx: usize) -> Option<Lease> {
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

    pub(super) async fn server(&self, idx: usize) -> Option<Server> {
        self.inner
            .lock()
            .await
            .states
            .get(idx)
            .map(|st| st.server.clone())
    }

    pub(super) async fn attempt_deadline(&self, idx: usize) -> Duration {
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

    pub(super) async fn hedge_delay(&self, idx: usize) -> Duration {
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

    pub(super) async fn release_neutral(&self, idx: usize, gen: u64) {
        let mut inner = self.inner.lock().await;
        if inner.generation != gen {
            return;
        }
        if let Some(st) = inner.states.get_mut(idx) {
            st.in_flight = st.in_flight.saturating_sub(1);
        }
    }

    #[cfg(test)]
    pub(super) async fn record_latency(&self, idx: usize, latency_ms: f64) {
        let gen = self.inner.lock().await.generation;
        self.record_latency_gen(idx, gen, latency_ms).await;
    }

    /// Record a latency sample without success/failure bookkeeping (used
    /// for attempt-deadline expiries so slow hosts learn longer deadlines).
    pub(super) async fn record_latency_gen(&self, idx: usize, gen: u64, latency_ms: f64) {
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

    pub(super) async fn report_success_gen(&self, idx: usize, gen: u64, bps: f64, latency_ms: f64) {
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
    pub(super) async fn report_success(&self, idx: usize, bps: f64, latency_ms: f64) {
        let gen = self.inner.lock().await.generation;
        self.report_success_gen(idx, gen, bps, latency_ms).await;
    }

    pub(super) async fn report_failure_gen(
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
    pub(super) async fn report_failure(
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
    pub(super) async fn penalize(&self, idx: usize) {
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
    pub(super) async fn clear_auth_gen(&self, idx: usize, gen: u64, depot_id: u32) {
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

#[cfg(test)]
mod tests {
    use super::*;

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
}
