use std::collections::{HashMap, VecDeque};
use std::sync::Arc;
use std::time::Duration;

use bytes::Bytes;
use sha1::{Digest, Sha1};
use tokio::sync::{mpsc, OnceCell, OwnedSemaphorePermit, Semaphore, SemaphorePermit};
use tokio_util::sync::CancellationToken;

use crate::chunk;
use crate::fetcher::FetchError;
use crate::manifest::ManifestChunk;
use crate::types::{ChunkId, DepotId, DepotKey};

use super::routing::LazyFetcher;
use super::types::OmegaEvent;

/// Job-wide declared payload budget, not a bound on RSS or actual HTTP body sizes.
pub(super) const CHUNK_PAYLOAD_BUDGET_BYTES: usize = 128 * 1024 * 1024;
const DEDUP_LRU_CAP: usize = 32;
const DEDUP_LRU_BYTES: usize = 32 * 1024 * 1024;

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
pub(super) struct PayloadBudget {
    sem: Arc<Semaphore>,
    capacity: usize,
}

/// Cancel-raced CPU-pool acquire (borrowed permit).
pub(super) async fn acquire_cpu_permit<'a>(
    sem: &'a Semaphore,
    cancel: &CancellationToken,
) -> Result<SemaphorePermit<'a>, String> {
    tokio::select! {
        biased;
        _ = cancel.cancelled() => Err("cancelled".to_owned()),
        res = sem.acquire() => res.map_err(|_| "cpu pool closed".to_owned()),
    }
}

/// Cancel-raced CPU-pool acquire (owned permit).
pub(super) async fn acquire_cpu_permit_owned(
    sem: &Arc<Semaphore>,
    cancel: &CancellationToken,
) -> Result<OwnedSemaphorePermit, String> {
    let sem = sem.clone();
    tokio::select! {
        biased;
        _ = cancel.cancelled() => Err("cancelled".to_owned()),
        res = sem.acquire_owned() => res.map_err(|_| "cpu pool closed".to_owned()),
    }
}

#[derive(Clone)]
pub(super) struct TrackedBytes {
    bytes: Bytes,
    _permit: Arc<OwnedSemaphorePermit>,
}

impl TrackedBytes {
    pub(super) fn len(&self) -> usize {
        self.bytes.len()
    }
}

impl AsRef<[u8]> for TrackedBytes {
    fn as_ref(&self) -> &[u8] {
        &self.bytes
    }
}

impl PayloadBudget {
    pub(super) fn new(capacity_bytes: usize) -> Self {
        let max_permits = Semaphore::MAX_PERMITS.min(u32::MAX as usize);
        let capacity = capacity_bytes.clamp(1, max_permits);
        Self {
            sem: Arc::new(Semaphore::new(capacity)),
            capacity,
        }
    }

    pub(super) fn charge_for(chunk: &ManifestChunk) -> usize {
        usize::try_from(
            chunk
                .uncompressed_size
                .max(chunk.compressed_size.unwrap_or(0)),
        )
        .unwrap_or(usize::MAX)
    }

    pub(super) async fn acquire(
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
pub(super) struct ChunkCacheKey {
    pub(super) sha1: [u8; 20],
    pub(super) size: u32,
    pub(super) checksum: u32,
}

type SharedChunkCell = Arc<OnceCell<std::result::Result<TrackedBytes, String>>>;

struct DedupState {
    inflight: HashMap<ChunkCacheKey, (u32, SharedChunkCell)>,
    recent_order: VecDeque<ChunkCacheKey>,
    recent_map: HashMap<ChunkCacheKey, TrackedBytes>,
    remaining_uses: HashMap<ChunkCacheKey, u32>,
}

pub(super) struct ChunkDedupCache {
    state: std::sync::Mutex<DedupState>,
    cache_bytes: Arc<Semaphore>,
    payload_budget: Arc<PayloadBudget>,
}

impl ChunkDedupCache {
    pub(super) fn new(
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

    pub(super) async fn get_or_fetch(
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

        let cpu_permit = acquire_cpu_permit_owned(cpu_sem, &cancel).await?;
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

#[cfg(test)]
mod tests {
    use super::super::types::{JobRequest, ServerSource};
    use super::*;
    use crate::cdn::Server;
    use crate::fetcher::Control;
    use crate::manifest::ManifestChunk;
    use std::path::PathBuf;
    use std::sync::atomic::Ordering;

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
    async fn acquire_cpu_permit_cancelled_while_blocked() {
        let sem = Arc::new(Semaphore::new(1));
        let _held = sem.clone().acquire_owned().await.unwrap();
        let cancel = CancellationToken::new();
        let canceller = cancel.clone();
        tokio::spawn(async move {
            tokio::time::sleep(Duration::from_millis(50)).await;
            canceller.cancel();
        });
        let res =
            tokio::time::timeout(Duration::from_secs(2), acquire_cpu_permit(&sem, &cancel)).await;
        match res {
            Ok(Err(e)) => assert_eq!(e, "cancelled"),
            other => panic!("expected prompt Err(cancelled), got {other:?}"),
        }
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
}
