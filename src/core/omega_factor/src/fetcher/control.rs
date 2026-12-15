use std::future::Future;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

use tokio::sync::Notify;
use tokio_util::sync::CancellationToken;

use super::FetchError;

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
    pub(super) cancel: CancellationToken,
    pub(super) notify: Notify,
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
pub(super) enum ActiveWait<T> {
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
pub(super) async fn wait_active<T, F>(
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
pub(super) fn active_elapsed_since(started: Instant, deliberate: Duration) -> Duration {
    started.elapsed().saturating_sub(deliberate)
}

#[cfg(test)]
mod tests {
    use super::super::FetchError;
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
}
