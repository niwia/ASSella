//! Offline integration tests: full pipeline against a fake CDN (wiremock).
//!
//! Chunk fixtures are built the way Steam builds them — plaintext →
//! VSZa/zstd frame → AES-256-CBC encrypt with an ECB-encrypted IV prefix —
//! and manifests are serialized with a minimal hand-written protobuf
//! writer, so the test exercises the real parse/decrypt/decompress/verify
//! path end to end.

use std::path::PathBuf;

use aes::cipher::BlockModeEncrypt;
use aes::Aes256;
use cbc::cipher::block_padding::{NoPadding, Pkcs7};
use cbc::cipher::KeyIvInit;
use omega_factor::types::ChunkId;
use sha1::{Digest, Sha1};

// Local shims so fixture-building code below reads unchanged while using
// omega-owned checksums.
struct Crc32(u32);
impl Crc32 {
    fn compute(data: &[u8]) -> Self {
        Self(omega_factor::journal::crc32_ieee(data))
    }
}
struct Sha1Hash([u8; 20]);
impl Sha1Hash {
    fn compute(data: &[u8]) -> Self {
        Self(Sha1::digest(data).into())
    }
}
struct SteamAdler32(u32);
impl SteamAdler32 {
    fn compute(data: &[u8]) -> Self {
        Self(omega_factor::chunk::steam_adler32(data))
    }
}
use tokio::sync::mpsc;
use wiremock::matchers::{method, path, path_regex};
use wiremock::{Mock, MockServer, ResponseTemplate};

use omega_factor::cdn::Server;
use omega_factor::engine::{DepotSpec, JobRequest, OmegaEvent, ServerSource};
use omega_factor::fetcher::Control;
use omega_factor::journal;

const DEPOT_ID: u32 = 731;
const MANIFEST_GID: u64 = 424242;
const KEY: [u8; 32] = [0x42; 32];

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

/// Build one Steam wire chunk: ECB(IV) || CBC(VSZa frame), PKCS7 padded.
fn make_wire_chunk(plaintext: &[u8]) -> (ChunkId, Vec<u8>) {
    let compressed = zstd::bulk::compress(plaintext, 3).expect("zstd compress");
    let mut frame = Vec::new();
    frame.extend_from_slice(b"VSZa");
    frame.extend_from_slice(&Crc32::compute(&compressed).0.to_le_bytes());
    frame.extend_from_slice(&compressed);
    frame.extend_from_slice(&Crc32::compute(&compressed).0.to_le_bytes());
    frame.extend_from_slice(&(plaintext.len() as u64).to_le_bytes());
    frame.extend_from_slice(b"zsv");

    let iv = [7u8; 16];
    // ECB(key, iv): encrypt the IV block with a zero IV (CBC with IV=0 on a
    // single block is exactly ECB encryption of that block).
    let enc_iv = cbc::Encryptor::<Aes256>::new_from_slices(&KEY, &[0u8; 16])
        .expect("key/iv size")
        .encrypt_padded_vec::<NoPadding>(&iv);
    let enc_body = cbc::Encryptor::<Aes256>::new_from_slices(&KEY, &iv)
        .expect("key/iv size")
        .encrypt_padded_vec::<Pkcs7>(&frame);
    let mut wire = enc_iv;
    wire.extend_from_slice(&enc_body);
    (ChunkId(Sha1Hash::compute(plaintext).0), wire)
}

// --- minimal protobuf writer for ContentManifestPayload/Metadata -----------
fn varint(out: &mut Vec<u8>, mut v: u64) {
    loop {
        if v < 0x80 {
            out.push(v as u8);
            break;
        }
        out.push((v as u8 & 0x7F) | 0x80);
        v >>= 7;
    }
}
fn tag(out: &mut Vec<u8>, field: u32, wire: u32) {
    varint(out, ((field << 3) | wire) as u64);
}
fn len_field(out: &mut Vec<u8>, field: u32, payload: &[u8]) {
    tag(out, field, 2);
    varint(out, payload.len() as u64);
    out.extend_from_slice(payload);
}
fn varint_field(out: &mut Vec<u8>, field: u32, v: u64) {
    tag(out, field, 0);
    varint(out, v);
}
fn fixed32_field(out: &mut Vec<u8>, field: u32, v: u32) {
    tag(out, field, 5);
    out.extend_from_slice(&v.to_le_bytes());
}

struct TestFile {
    name: String,
    content: Vec<u8>,
    chunks: Vec<(ChunkId, u32, u32, u64)>, // id, adler, uncompressed_len, offset
}

fn serialize_manifest(files: &[TestFile]) -> Vec<u8> {
    serialize_manifest_for(files, DEPOT_ID, MANIFEST_GID)
}

fn manifest_payload(files: &[TestFile]) -> Vec<u8> {
    let mut payload = Vec::new();
    for f in files {
        let mut mapping = Vec::new();
        len_field(&mut mapping, 1, f.name.as_bytes());
        varint_field(&mut mapping, 2, f.content.len() as u64);
        varint_field(&mut mapping, 3, 0);
        len_field(&mut mapping, 5, &Sha1Hash::compute(&f.content).0);
        for (id, adler, len, offset) in &f.chunks {
            let mut chunk = Vec::new();
            len_field(&mut chunk, 1, &id.0);
            fixed32_field(&mut chunk, 2, *adler);
            varint_field(&mut chunk, 3, *offset);
            varint_field(&mut chunk, 4, *len as u64);
            varint_field(&mut chunk, 5, *len as u64);
            len_field(&mut mapping, 6, &chunk);
        }
        len_field(&mut payload, 1, &mapping);
    }
    payload
}

/// Like `serialize_manifest` but with explicit metadata depot/GID, for
/// tests whose specs use non-default ids (the engine validates metadata
/// against the spec, as with real manifests).
fn serialize_manifest_for(files: &[TestFile], depot_id: u32, gid: u64) -> Vec<u8> {
    let payload = manifest_payload(files);
    let total: u64 = files.iter().map(|f| f.content.len() as u64).sum();
    let mut metadata = Vec::new();
    varint_field(&mut metadata, 1, depot_id as u64);
    varint_field(&mut metadata, 2, gid);
    varint_field(&mut metadata, 5, total);
    varint_field(&mut metadata, 6, total);

    let mut out = Vec::new();
    for (magic, section) in [(0x1B81_B817u32, &payload), (0x1F4D_B10Bu32, &metadata)] {
        out.extend_from_slice(&magic.to_le_bytes());
        out.extend_from_slice(&(section.len() as u32).to_le_bytes());
        out.extend_from_slice(section);
    }
    out.extend_from_slice(&0xD64B_F064u32.to_le_bytes()); // EndOfManifest
    out
}

/// Payload-only manifest with NO metadata section: parsed manifests carry
/// `depot_id: None, manifest_id: None` (legacy payload-only shape).
fn serialize_manifest_no_metadata(files: &[TestFile]) -> Vec<u8> {
    let payload = manifest_payload(files);
    let mut out = Vec::new();
    out.extend_from_slice(&0x1B81_B817u32.to_le_bytes());
    out.extend_from_slice(&(payload.len() as u32).to_le_bytes());
    out.extend_from_slice(&payload);
    out.extend_from_slice(&0xD64B_F064u32.to_le_bytes()); // EndOfManifest
    out
}

fn pattern(seed: u8, n: usize) -> Vec<u8> {
    (0..n).map(|i| seed.wrapping_add((i % 251) as u8)).collect()
}

/// Build a 2-file depot with 3 chunks; returns (manifest bytes, chunk wires).
#[allow(clippy::type_complexity)]
fn build_fixture() -> (Vec<u8>, Vec<(ChunkId, Vec<u8>)>, Vec<(String, Vec<u8>)>) {
    let hello = pattern(1, 70_001);
    let data = pattern(9, 12_345);
    let file1: Vec<u8> = hello[..40_000].to_vec();
    let file2: Vec<u8> = hello[40_000..].to_vec();

    let mut wires = Vec::new();
    let mut mk_chunks = |parts: &[Vec<u8>]| -> Vec<(ChunkId, u32, u32, u64)> {
        let mut offset = 0u64;
        let mut out = Vec::new();
        for part in parts {
            let (id, wire) = make_wire_chunk(part);
            out.push((id, SteamAdler32::compute(part).0, part.len() as u32, offset));
            offset += part.len() as u64;
            wires.push((id, wire));
        }
        out
    };
    let chunks1 = mk_chunks(&[file1.clone(), file2.clone()]);
    let chunks2 = mk_chunks(std::slice::from_ref(&data));

    let files = vec![
        TestFile {
            name: "hello.txt".into(),
            content: hello.clone(),
            chunks: chunks1,
        },
        TestFile {
            name: "data.bin".into(),
            content: data.clone(),
            chunks: chunks2,
        },
    ];
    let manifest = serialize_manifest(&files);
    (
        manifest,
        wires,
        vec![("hello.txt".into(), hello), ("data.bin".into(), data)],
    )
}

async fn mount_chunks(server: &MockServer, wires: &[(ChunkId, Vec<u8>)]) {
    for (id, wire) in wires {
        let hex_id = id.to_string();
        Mock::given(method("GET"))
            .and(path(format!("/depot/{DEPOT_ID}/chunk/{hex_id}")))
            .respond_with(ResponseTemplate::new(200).set_body_bytes(wire.clone()))
            .mount(server)
            .await;
    }
}

fn drain_events() -> (
    mpsc::Sender<OmegaEvent>,
    tokio::task::JoinHandle<Vec<OmegaEvent>>,
) {
    let (tx, mut rx) = mpsc::channel::<OmegaEvent>(4096);
    let handle = tokio::spawn(async move {
        let mut events = Vec::new();
        while let Some(ev) = rx.recv().await {
            events.push(ev);
        }
        events
    });
    (tx, handle)
}

#[tokio::test(flavor = "multi_thread")]
async fn downloads_fresh_depot_end_to_end() {
    let (manifest_bytes, wires, expected) = build_fixture();
    let server = MockServer::start().await;
    mount_chunks(&server, &wires).await;

    let dir = tempfile::tempdir().unwrap();
    let manifest_path = dir
        .path()
        .join(format!("{DEPOT_ID}_{MANIFEST_GID}.manifest"));
    std::fs::write(&manifest_path, &manifest_bytes).unwrap();
    let out_dir = dir.path().join("out");

    let mut req = JobRequest::new(480, out_dir.clone());
    req.depots = vec![DepotSpec {
        depot_id: DEPOT_ID,
        manifest_id: MANIFEST_GID,
        manifest_path,
        key_hex: hex(&KEY),
    }];
    req.max_concurrency = 4;
    req.servers = ServerSource::Explicit(vec![Server::parse_explicit(&format!(
        "http://{}",
        server.address()
    ))
    .unwrap()]);

    let (tx, drain) = drain_events();
    let report = omega_factor::run_job(req, Control::new(4), tx)
        .await
        .expect("job runs");
    let events = drain.await.unwrap();

    assert!(report.success(), "report: {report:?}");
    assert_eq!(report.depots.len(), 1);
    assert_eq!(report.depots[0].files_completed, 2);
    assert!(report.wire_bytes > 0, "report={report:?} events={events:?}");
    assert_eq!(report.chunks_fetched, 3);
    assert!(events
        .iter()
        .any(|e| matches!(e, OmegaEvent::DepotStarted { total_files: 2, .. })));
    assert!(events
        .iter()
        .any(|e| matches!(e, OmegaEvent::JobFinished { success: true, .. })));

    for (name, content) in &expected {
        let got = std::fs::read(out_dir.join(name)).unwrap_or_else(|e| panic!("{name}: {e}"));
        assert_eq!(&got, content, "file {name} mismatch");
        let mut planned = None;
        let mut written = 0u64;
        for event in &events {
            match event {
                OmegaEvent::FilePlan { depot_id, filename, total_bytes, .. }
                    if *depot_id == DEPOT_ID && filename == name => {
                    planned = Some(*total_bytes);
                }
                OmegaEvent::ChunkCompleted { depot_id, filename, bytes, .. }
                    if *depot_id == DEPOT_ID && filename == name => {
                    assert!(planned.is_some(), "chunk before plan for {name}");
                    written += bytes;
                }
                _ => {}
            }
        }
        assert_eq!(planned, Some(content.len() as u64), "{name}");
        assert_eq!(written, content.len() as u64, "{name}");
    }

    let (records, _) = journal::replay(&out_dir.join(".omega/journal.log")).unwrap();
    assert!(records.iter().any(|r| r.kind == "depot_completed"));
    assert!(records.iter().any(|r| r.kind == "job_finished"));

    // Phase/counter-rich events: per-file plans with exact fetch wire
    // bytes, and progress carrying verified (local hash) bytes separately
    // from wire bytes.
    assert!(
        events.iter().any(|e| matches!(
            e,
            OmegaEvent::FilePlan { fetch_wire_bytes, .. } if *fetch_wire_bytes > 0
        )),
        "expected a FilePlan with fetch_wire_bytes > 0"
    );
    let verified_first = events.iter().find_map(|e| {
        if let OmegaEvent::Progress { verified_bytes, .. } = e {
            Some(*verified_bytes)
        } else {
            None
        }
    });
    assert_eq!(
        verified_first,
        Some(0),
        "missing destination must contribute 0 initial verified_bytes"
    );
    let verified_final = events.iter().rev().find_map(|e| {
        if let OmegaEvent::Progress { verified_bytes, .. } = e {
            Some(*verified_bytes)
        } else {
            None
        }
    });
    let expected_verified: u64 = expected.iter().map(|(_, b)| b.len() as u64).sum();
    assert_eq!(
        verified_final,
        Some(expected_verified),
        "final assembled-file SHA-1 verification should equal exact bytes hashed"
    );

    // ASSella/DepotDownloaderMod compat artifacts: flat manifest + .sha.
    let flat = out_dir
        .join(".DepotDownloader")
        .join(format!("{DEPOT_ID}_{MANIFEST_GID}.manifest"));
    assert_eq!(std::fs::read(&flat).unwrap(), manifest_bytes);
    let sha_path = format!("{}.sha", flat.display());
    let sha = std::fs::read(&sha_path).unwrap();
    assert_eq!(sha.len(), 20);
    assert_eq!(sha.as_slice(), &Sha1Hash::compute(&manifest_bytes).0);

    // Persisted job spec: completed, keys/proxy secrets absent.
    let spec = omega_factor::load_job_spec(&out_dir).unwrap();
    assert_eq!(spec.status, "completed");
    assert!(spec.request.depots[0].key_hex.is_empty());
    let job_raw = std::fs::read_to_string(omega_factor::jobspec::spec_path(&out_dir)).unwrap();
    assert!(!job_raw.contains(&hex(&KEY)), "depot key must not persist");
    assert!(omega_factor::find_incomplete_jobs(&out_dir).is_empty());
}

#[tokio::test(flavor = "multi_thread")]
async fn rotates_past_forbidden_server() {
    let (manifest_bytes, wires, expected) = build_fixture();
    let bad = MockServer::start().await;
    let good = MockServer::start().await;
    // One catch-all 403 mock: the fetcher should hit the bad host at least
    // once, mark it auth-required, and move everything else to the good host.
    Mock::given(method("GET"))
        .and(path_regex(format!("/depot/{DEPOT_ID}/chunk/.*")))
        .respond_with(ResponseTemplate::new(403))
        .expect(1..=10)
        .mount(&bad)
        .await;
    mount_chunks(&good, &wires).await;

    let dir = tempfile::tempdir().unwrap();
    let manifest_path: PathBuf = dir
        .path()
        .join(format!("{DEPOT_ID}_{MANIFEST_GID}.manifest"));
    std::fs::write(&manifest_path, &manifest_bytes).unwrap();
    let out_dir = dir.path().join("out");

    let mut req = JobRequest::new(480, out_dir.clone());
    req.depots = vec![DepotSpec {
        depot_id: DEPOT_ID,
        manifest_id: MANIFEST_GID,
        manifest_path,
        key_hex: hex(&KEY),
    }];
    req.max_concurrency = 4;
    req.servers = ServerSource::Explicit(vec![
        Server::parse_explicit(&format!("http://{}", bad.address())).unwrap(),
        Server::parse_explicit(&format!("http://{}", good.address())).unwrap(),
    ]);

    let (tx, drain) = drain_events();
    let report = omega_factor::run_job(req, Control::new(4), tx)
        .await
        .expect("job runs");
    let _ = drain.await.unwrap();
    bad.verify().await;

    assert!(report.success(), "403 rotation failed: {report:?}");
    let got = std::fs::read(out_dir.join(&expected[0].0)).unwrap();
    assert_eq!(got, expected[0].1);
}

#[tokio::test(flavor = "multi_thread")]
async fn control_pause_blocks_and_cancel_unblocks() {
    use omega_factor::fetcher::Control as C;
    // Pause gate: acquire beyond limit blocks until resumed. We test via a
    // fetcher-level permit indirectly: paused Control + cancelled token.
    let control = C::new(1);
    control.set_paused(true);
    let token = control.cancel_token();
    let c2 = control.clone();
    let waiter = tokio::spawn(async move {
        tokio::select! {
            _ = token.cancelled() => "cancelled",
            _ = tokio::time::sleep(std::time::Duration::from_secs(5)) => "timeout",
        }
    });
    // Cancel while paused: the gate's waiters must observe cancellation.
    tokio::time::sleep(std::time::Duration::from_millis(50)).await;
    c2.cancel();
    let outcome = tokio::time::timeout(std::time::Duration::from_secs(1), waiter)
        .await
        .expect("waiter should finish promptly after cancel")
        .unwrap();
    assert_eq!(outcome, "cancelled");
}

#[tokio::test(flavor = "multi_thread")]
async fn deduplicates_repeated_chunks_across_files() {
    // Two files sharing the exact same chunk payload: CDN must receive 1 GET.
    let shared_chunk = pattern(3, 32_768);
    let (id, wire) = make_wire_chunk(&shared_chunk);
    let adler = SteamAdler32::compute(&shared_chunk).0;
    let files = vec![
        TestFile {
            name: "copy_a.bin".into(),
            content: shared_chunk.clone(),
            chunks: vec![(id, adler, shared_chunk.len() as u32, 0)],
        },
        TestFile {
            name: "copy_b.bin".into(),
            content: shared_chunk.clone(),
            chunks: vec![(id, adler, shared_chunk.len() as u32, 0)],
        },
    ];
    let manifest_bytes = serialize_manifest(&files);

    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .and(path(format!("/depot/{DEPOT_ID}/chunk/{id}")))
        .respond_with(ResponseTemplate::new(200).set_body_bytes(wire))
        .expect(1)
        .mount(&server)
        .await;

    let dir = tempfile::tempdir().unwrap();
    let manifest_path = dir
        .path()
        .join(format!("{DEPOT_ID}_{MANIFEST_GID}.manifest"));
    std::fs::write(&manifest_path, &manifest_bytes).unwrap();
    let out_dir = dir.path().join("out");

    let mut req = JobRequest::new(480, out_dir.clone());
    req.depots = vec![DepotSpec {
        depot_id: DEPOT_ID,
        manifest_id: MANIFEST_GID,
        manifest_path,
        key_hex: hex(&KEY),
    }];
    req.max_concurrency = 4;
    req.servers = ServerSource::Explicit(vec![Server::parse_explicit(&format!(
        "http://{}",
        server.address()
    ))
    .unwrap()]);

    let (tx, drain) = drain_events();
    let report = omega_factor::run_job(req, Control::new(4), tx)
        .await
        .expect("job runs");
    let _ = drain.await.unwrap();
    server.verify().await;

    assert!(report.success(), "report: {report:?}");
    assert_eq!(report.chunks_fetched, 1);
    assert_eq!(
        std::fs::read(out_dir.join("copy_a.bin")).unwrap(),
        shared_chunk
    );
    assert_eq!(
        std::fs::read(out_dir.join("copy_b.bin")).unwrap(),
        shared_chunk
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn rerun_verify_false_skips_unchanged_without_network() {
    let (manifest_bytes, wires, _) = build_fixture();
    let server = MockServer::start().await;
    mount_chunks(&server, &wires).await;

    let dir = tempfile::tempdir().unwrap();
    let manifest_path = dir
        .path()
        .join(format!("{DEPOT_ID}_{MANIFEST_GID}.manifest"));
    std::fs::write(&manifest_path, &manifest_bytes).unwrap();
    let out_dir = dir.path().join("out");

    let make_req = |srv: &MockServer| {
        let mut req = JobRequest::new(480, out_dir.clone());
        req.depots = vec![DepotSpec {
            depot_id: DEPOT_ID,
            manifest_id: MANIFEST_GID,
            manifest_path: manifest_path.clone(),
            key_hex: hex(&KEY),
        }];
        req.verify = false;
        req.servers = ServerSource::Explicit(vec![Server::parse_explicit(&format!(
            "http://{}",
            srv.address()
        ))
        .unwrap()]);
        req
    };

    let (tx, drain) = drain_events();
    let r1 = omega_factor::run_job(make_req(&server), Control::new(4), tx)
        .await
        .unwrap();
    let _ = drain.await.unwrap();
    assert!(r1.success());

    // Second run against an empty server (0 chunks mounted): must skip cleanly.
    let empty_server = MockServer::start().await;
    let (tx2, drain2) = drain_events();
    let r2 = omega_factor::run_job(make_req(&empty_server), Control::new(4), tx2)
        .await
        .unwrap();
    let _ = drain2.await.unwrap();
    assert!(r2.success(), "rerun failed: {r2:?}");
    assert_eq!(r2.wire_bytes, 0);
    assert_eq!(r2.chunks_fetched, 0);
    assert_eq!(r2.depots[0].files_skipped, 2);
}

#[tokio::test(flavor = "multi_thread")]
async fn journal_resume_skips_completed_file_without_rehash() {
    let (manifest_bytes, wires, expected) = build_fixture();
    let server = MockServer::start().await;
    // Only mount data.bin's chunk (wires[2]); hello.txt's chunks are NOT mounted.
    mount_chunks(&server, &wires[2..3]).await;

    let dir = tempfile::tempdir().unwrap();
    let manifest_path = dir
        .path()
        .join(format!("{DEPOT_ID}_{MANIFEST_GID}.manifest"));
    std::fs::write(&manifest_path, &manifest_bytes).unwrap();
    let out_dir = dir.path().join("out");
    std::fs::create_dir_all(&out_dir).unwrap();
    // Pre-place hello.txt on disk and seed an incomplete journal recording it done.
    std::fs::write(out_dir.join("hello.txt"), &expected[0].1).unwrap();
    {
        let mut j = journal::JournalWriter::create(&out_dir.join(".omega/journal.log")).unwrap();
        j.write_record(&journal::Record::depot_started(DEPOT_ID, MANIFEST_GID))
            .unwrap();
        j.write_record(&journal::Record::file_completed(
            DEPOT_ID,
            MANIFEST_GID,
            "hello.txt",
            expected[0].1.len() as u64,
            None,
        ))
        .unwrap();
        j.sync().unwrap();
    }

    let mut req = JobRequest::new(480, out_dir.clone());
    req.depots = vec![DepotSpec {
        depot_id: DEPOT_ID,
        manifest_id: MANIFEST_GID,
        manifest_path,
        key_hex: hex(&KEY),
    }];
    req.servers = ServerSource::Explicit(vec![Server::parse_explicit(&format!(
        "http://{}",
        server.address()
    ))
    .unwrap()]);

    let (tx, drain) = drain_events();
    let report = omega_factor::run_job(req, Control::new(4), tx)
        .await
        .unwrap();
    let _ = drain.await.unwrap();

    assert!(report.success(), "journal resume failed: {report:?}");
    assert_eq!(report.chunks_fetched, 1);
    assert_eq!(report.depots[0].files_skipped, 1);
    assert_eq!(report.depots[0].files_completed, 1);
    assert_eq!(
        std::fs::read(out_dir.join("data.bin")).unwrap(),
        expected[1].1
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn wrong_key_fails_fast_without_retry_storm() {
    let (_, wires, _) = build_fixture();
    let data = pattern(5, 8_192);
    let (id, wire) = make_wire_chunk(&data);
    let files = vec![TestFile {
        name: "secret.bin".into(),
        content: data.clone(),
        chunks: vec![(id, SteamAdler32::compute(&data).0, data.len() as u32, 0)],
    }];
    let manifest_bytes = serialize_manifest(&files);
    let _ = wires;

    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .and(path(format!("/depot/{DEPOT_ID}/chunk/{id}")))
        .respond_with(ResponseTemplate::new(200).set_body_bytes(wire))
        .expect(1..=2)
        .mount(&server)
        .await;

    let dir = tempfile::tempdir().unwrap();
    let manifest_path = dir
        .path()
        .join(format!("{DEPOT_ID}_{MANIFEST_GID}.manifest"));
    std::fs::write(&manifest_path, &manifest_bytes).unwrap();
    let out_dir = dir.path().join("out");

    let bad_key = [0x99u8; 32];
    let mut req = JobRequest::new(480, out_dir);
    req.depots = vec![DepotSpec {
        depot_id: DEPOT_ID,
        manifest_id: MANIFEST_GID,
        manifest_path,
        key_hex: hex(&bad_key),
    }];
    req.servers = ServerSource::Explicit(vec![Server::parse_explicit(&format!(
        "http://{}",
        server.address()
    ))
    .unwrap()]);

    let (tx, drain) = drain_events();
    let report = omega_factor::run_job(req, Control::new(4), tx)
        .await
        .unwrap();
    let _ = drain.await.unwrap();
    server.verify().await;

    assert!(report.has_failures());
    assert!(report.depots[0].message.contains("wrong depot key"));
}

#[tokio::test(flavor = "multi_thread")]
async fn delta_update_reuses_old_chunks_and_prunes_removed_files() {
    let shared = pattern(11, 32_768);
    let stale = pattern(22, 4_096);
    let added = pattern(33, 4_096);

    let (c_shared_id, c_shared_wire) = make_wire_chunk(&shared);
    let (c_stale_id, c_stale_wire) = make_wire_chunk(&stale);
    let (c_added_id, c_added_wire) = make_wire_chunk(&added);

    let v1_files = vec![
        TestFile {
            name: "keep.bin".into(),
            content: shared.clone(),
            chunks: vec![(
                c_shared_id,
                SteamAdler32::compute(&shared).0,
                shared.len() as u32,
                0,
            )],
        },
        TestFile {
            name: "obsolete.txt".into(),
            content: stale.clone(),
            chunks: vec![(
                c_stale_id,
                SteamAdler32::compute(&stale).0,
                stale.len() as u32,
                0,
            )],
        },
    ];
    let v1_manifest = serialize_manifest_for(&v1_files, DEPOT_ID, 111);

    // v2 renames keep.bin -> moved/keep.bin (chunk moved to a different file!)
    // and replaces obsolete.txt with fresh.txt.
    let v2_files = vec![
        TestFile {
            name: "moved\\keep.bin".into(),
            content: shared.clone(),
            chunks: vec![(
                c_shared_id,
                SteamAdler32::compute(&shared).0,
                shared.len() as u32,
                0,
            )],
        },
        TestFile {
            name: "fresh.txt".into(),
            content: added.clone(),
            chunks: vec![(
                c_added_id,
                SteamAdler32::compute(&added).0,
                added.len() as u32,
                0,
            )],
        },
    ];
    let v2_manifest = serialize_manifest_for(&v2_files, DEPOT_ID, 222);

    let dir = tempfile::tempdir().unwrap();
    let out_dir = dir.path().join("out");

    // Step 1: install v1.
    let srv1 = MockServer::start().await;
    mount_chunks(
        &srv1,
        &[(c_shared_id, c_shared_wire), (c_stale_id, c_stale_wire)],
    )
    .await;
    let m1_path = dir.path().join(format!("{DEPOT_ID}_111.manifest"));
    std::fs::write(&m1_path, &v1_manifest).unwrap();
    let mut req1 = JobRequest::new(480, out_dir.clone());
    req1.depots = vec![DepotSpec {
        depot_id: DEPOT_ID,
        manifest_id: 111,
        manifest_path: m1_path,
        key_hex: hex(&KEY),
    }];
    req1.servers = ServerSource::Explicit(vec![Server::parse_explicit(&format!(
        "http://{}",
        srv1.address()
    ))
    .unwrap()]);
    let (tx1, d1) = drain_events();
    let r1 = omega_factor::run_job(req1, Control::new(4), tx1)
        .await
        .unwrap();
    let _ = d1.await.unwrap();
    assert!(r1.success());

    // Step 2: update to v2; only c_added should be fetched!
    let srv2 = MockServer::start().await;
    mount_chunks(&srv2, &[(c_added_id, c_added_wire)]).await;
    let m2_path = dir.path().join(format!("{DEPOT_ID}_222.manifest"));
    std::fs::write(&m2_path, &v2_manifest).unwrap();
    let mut req2 = JobRequest::new(480, out_dir.clone());
    req2.depots = vec![DepotSpec {
        depot_id: DEPOT_ID,
        manifest_id: 222,
        manifest_path: m2_path,
        key_hex: hex(&KEY),
    }];
    req2.servers = ServerSource::Explicit(vec![Server::parse_explicit(&format!(
        "http://{}",
        srv2.address()
    ))
    .unwrap()]);
    let (tx2, d2) = drain_events();
    let r2 = omega_factor::run_job(req2, Control::new(4), tx2)
        .await
        .unwrap();
    let _ = d2.await.unwrap();

    assert!(r2.success(), "delta update failed: {r2:?}");
    assert_eq!(r2.chunks_fetched, 1, "should only fetch fresh.txt chunk");
    assert_eq!(r2.depots[0].files_removed, 2);
    assert!(!out_dir.join("obsolete.txt").exists());
    assert!(!out_dir.join("keep.bin").exists());
    assert_eq!(
        std::fs::read(out_dir.join("moved/keep.bin")).unwrap(),
        shared
    );
    assert_eq!(std::fs::read(out_dir.join("fresh.txt")).unwrap(), added);
}

#[tokio::test(flavor = "multi_thread")]
async fn deduplicates_chunks_across_concurrent_depots() {
    // Two depots in one job sharing an identical chunk payload.
    // Wait until depot 1 finishes or run concurrently: recent_map shares across depots!
    let shared_chunk = pattern(17, 16_384);
    let (id, wire) = make_wire_chunk(&shared_chunk);
    let adler = SteamAdler32::compute(&shared_chunk).0;
    let d1_files = vec![TestFile {
        name: "d1.bin".into(),
        content: shared_chunk.clone(),
        chunks: vec![(id, adler, shared_chunk.len() as u32, 0)],
    }];
    let d2_files = vec![TestFile {
        name: "d2.bin".into(),
        content: shared_chunk.clone(),
        chunks: vec![(id, adler, shared_chunk.len() as u32, 0)],
    }];
    let m1 = serialize_manifest_for(&d1_files, DEPOT_ID, 1);
    let m2 = serialize_manifest_for(&d2_files, 732, 2);

    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .and(path_regex(format!("/depot/(?:{DEPOT_ID}|732)/chunk/{id}")))
        .respond_with(ResponseTemplate::new(200).set_body_bytes(wire))
        .expect(1)
        .mount(&server)
        .await;

    let dir = tempfile::tempdir().unwrap();
    let p1 = dir.path().join("731_1.manifest");
    let p2 = dir.path().join("732_2.manifest");
    std::fs::write(&p1, &m1).unwrap();
    std::fs::write(&p2, &m2).unwrap();
    let out_dir = dir.path().join("out");

    let mut req = JobRequest::new(480, out_dir.clone());
    req.depots = vec![
        DepotSpec {
            depot_id: DEPOT_ID,
            manifest_id: 1,
            manifest_path: p1,
            key_hex: hex(&KEY),
        },
        DepotSpec {
            depot_id: 732,
            manifest_id: 2,
            manifest_path: p2,
            key_hex: hex(&KEY),
        },
    ];
    req.servers = ServerSource::Explicit(vec![Server::parse_explicit(&format!(
        "http://{}",
        server.address()
    ))
    .unwrap()]);

    let (tx, drain) = drain_events();
    let report = omega_factor::run_job(req, Control::new(4), tx)
        .await
        .unwrap();
    let _ = drain.await.unwrap();
    server.verify().await;
    assert!(report.success(), "multi-depot failed: {report:?}");
    assert_eq!(report.chunks_fetched, 1);
    assert_eq!(std::fs::read(out_dir.join("d1.bin")).unwrap(), shared_chunk);
    assert_eq!(std::fs::read(out_dir.join("d2.bin")).unwrap(), shared_chunk);
}

#[tokio::test(flavor = "multi_thread")]
async fn control_live_scales_up_above_initial_limit() {
    let control = Control::new(1);
    let p1 = control.acquire().await.unwrap();
    assert_eq!(control.active_count(), 1);
    // Raise limit live from 1 -> 4 while p1 is held: p2 must acquire immediately.
    control.set_limit(4);
    let p2 = tokio::time::timeout(std::time::Duration::from_millis(200), control.acquire())
        .await
        .expect("live scale-up should immediately allow second permit")
        .unwrap();
    assert_eq!(control.active_count(), 2);
    drop(p2);
    drop(p1);
}

#[tokio::test(flavor = "multi_thread")]
async fn rejects_lancache_when_proxy_is_configured() {
    let dir = tempfile::tempdir().unwrap();
    let mut req = JobRequest::new(480, dir.path().join("out"));
    req.depots = vec![DepotSpec {
        depot_id: DEPOT_ID,
        manifest_id: MANIFEST_GID,
        manifest_path: dir.path().join("missing.manifest"),
        key_hex: hex(&KEY),
    }];
    req.servers = ServerSource::Lancache;
    req.proxy = Some("socks5h://127.0.0.1:1080".to_owned());

    let (tx, _drain) = drain_events();
    let err = omega_factor::run_job(req, Control::new(4), tx)
        .await
        .unwrap_err();
    assert!(err.to_string().contains("proxy"));
}

#[tokio::test(flavor = "multi_thread")]
async fn token_broker_mints_on_403_and_retries_same_host() {
    use std::sync::atomic::{AtomicUsize, Ordering};
    use std::sync::Arc;
    use wiremock::matchers::query_param;

    struct CountingBroker {
        calls: Arc<AtomicUsize>,
    }
    impl omega_factor::TokenBroker for CountingBroker {
        fn get_token(
            &self,
            _app_id: u32,
            _depot_id: u32,
            _host: &str,
        ) -> omega_factor::session::TokenFuture<'_> {
            self.calls.fetch_add(1, Ordering::SeqCst);
            Box::pin(async { Ok(Some("?__token__=minted123".to_owned())) })
        }
    }

    let (manifest_bytes, wires, expected) = build_fixture();
    let server = MockServer::start().await;

    // Requests WITH the minted token succeed (200).
    for (id, wire) in &wires {
        Mock::given(method("GET"))
            .and(path(format!("/depot/{DEPOT_ID}/chunk/{id}")))
            .and(query_param("__token__", "minted123"))
            .respond_with(ResponseTemplate::new(200).set_body_bytes(wire.clone()))
            .mount(&server)
            .await;
    }
    // Requests WITHOUT the token return 403.
    Mock::given(method("GET"))
        .and(path_regex(format!("/depot/{DEPOT_ID}/chunk/.*")))
        .respond_with(ResponseTemplate::new(403))
        .with_priority(10)
        .mount(&server)
        .await;

    let dir = tempfile::tempdir().unwrap();
    let manifest_path = dir
        .path()
        .join(format!("{DEPOT_ID}_{MANIFEST_GID}.manifest"));
    std::fs::write(&manifest_path, &manifest_bytes).unwrap();
    let out_dir = dir.path().join("out");

    let calls = Arc::new(AtomicUsize::new(0));
    let mut req = JobRequest::new(480, out_dir.clone());
    req.depots = vec![DepotSpec {
        depot_id: DEPOT_ID,
        manifest_id: MANIFEST_GID,
        manifest_path,
        key_hex: hex(&KEY),
    }];
    req.max_concurrency = 1;
    req.servers = ServerSource::Explicit(vec![Server::parse_explicit(&format!(
        "http://{}",
        server.address()
    ))
    .unwrap()]);
    req.token_broker = Some(Arc::new(CountingBroker {
        calls: calls.clone(),
    }));

    let (tx, drain) = drain_events();
    let report = omega_factor::run_job(req, Control::new(1), tx)
        .await
        .unwrap();
    let _ = drain.await.unwrap();

    assert!(report.success(), "token broker retry failed: {report:?}");
    assert_eq!(
        calls.load(Ordering::SeqCst),
        1,
        "token should be cached after 1 mint"
    );
    assert_eq!(
        std::fs::read(out_dir.join("hello.txt")).unwrap(),
        expected[0].1
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn multi_depot_prune_preserves_files_moved_to_sibling_depot() {
    let moved_bytes = pattern(51, 8_192);
    let gone_bytes = pattern(52, 4_096);
    let new_a_bytes = pattern(53, 4_096);
    let b_keep_bytes = pattern(54, 4_096);

    let (c_moved_id, c_moved_wire) = make_wire_chunk(&moved_bytes);
    let (c_gone_id, c_gone_wire) = make_wire_chunk(&gone_bytes);
    let (c_new_a_id, c_new_a_wire) = make_wire_chunk(&new_a_bytes);
    let (c_b_keep_id, c_b_keep_wire) = make_wire_chunk(&b_keep_bytes);

    let m_a_v1 = serialize_manifest_for(
        &[
            TestFile {
                name: "moved.bin".into(),
                content: moved_bytes.clone(),
                chunks: vec![(
                    c_moved_id,
                    SteamAdler32::compute(&moved_bytes).0,
                    moved_bytes.len() as u32,
                    0,
                )],
            },
            TestFile {
                name: "gone.txt".into(),
                content: gone_bytes.clone(),
                chunks: vec![(
                    c_gone_id,
                    SteamAdler32::compute(&gone_bytes).0,
                    gone_bytes.len() as u32,
                    0,
                )],
            },
        ],
        731,
        1,
    );
    let m_b_v1 = serialize_manifest_for(
        &[TestFile {
            name: "b_keep.bin".into(),
            content: b_keep_bytes.clone(),
            chunks: vec![(
                c_b_keep_id,
                SteamAdler32::compute(&b_keep_bytes).0,
                b_keep_bytes.len() as u32,
                0,
            )],
        }],
        732,
        1,
    );

    // v2: moved.bin moves from depot 731 -> depot 732!
    let m_a_v2 = serialize_manifest_for(
        &[TestFile {
            name: "new_a.bin".into(),
            content: new_a_bytes.clone(),
            chunks: vec![(
                c_new_a_id,
                SteamAdler32::compute(&new_a_bytes).0,
                new_a_bytes.len() as u32,
                0,
            )],
        }],
        731,
        2,
    );
    let m_b_v2 = serialize_manifest_for(
        &[
            TestFile {
                name: "b_keep.bin".into(),
                content: b_keep_bytes.clone(),
                chunks: vec![(
                    c_b_keep_id,
                    SteamAdler32::compute(&b_keep_bytes).0,
                    b_keep_bytes.len() as u32,
                    0,
                )],
            },
            TestFile {
                name: "moved.bin".into(),
                content: moved_bytes.clone(),
                chunks: vec![(
                    c_moved_id,
                    SteamAdler32::compute(&moved_bytes).0,
                    moved_bytes.len() as u32,
                    0,
                )],
            },
        ],
        732,
        2,
    );

    let server = MockServer::start().await;
    for (did, id, wire) in [
        (731, c_moved_id, c_moved_wire.clone()),
        (731, c_gone_id, c_gone_wire),
        (731, c_new_a_id, c_new_a_wire),
        (732, c_b_keep_id, c_b_keep_wire),
        (732, c_moved_id, c_moved_wire),
    ] {
        Mock::given(method("GET"))
            .and(path(format!("/depot/{did}/chunk/{id}")))
            .respond_with(ResponseTemplate::new(200).set_body_bytes(wire))
            .mount(&server)
            .await;
    }

    let dir = tempfile::tempdir().unwrap();
    let out_dir = dir.path().join("out");
    let srv_addr = format!("http://{}", server.address());

    let p_a1 = dir.path().join("731_1.manifest");
    let p_b1 = dir.path().join("732_1.manifest");
    std::fs::write(&p_a1, &m_a_v1).unwrap();
    std::fs::write(&p_b1, &m_b_v1).unwrap();

    let mut req1 = JobRequest::new(480, out_dir.clone());
    req1.depots = vec![
        DepotSpec {
            depot_id: 731,
            manifest_id: 1,
            manifest_path: p_a1,
            key_hex: hex(&KEY),
        },
        DepotSpec {
            depot_id: 732,
            manifest_id: 1,
            manifest_path: p_b1,
            key_hex: hex(&KEY),
        },
    ];
    req1.servers = ServerSource::Explicit(vec![Server::parse_explicit(&srv_addr).unwrap()]);
    let (tx1, d1) = drain_events();
    let r1 = omega_factor::run_job(req1, Control::new(4), tx1)
        .await
        .unwrap();
    let _ = d1.await.unwrap();
    assert!(r1.success());

    let p_a2 = dir.path().join("731_2.manifest");
    let p_b2 = dir.path().join("732_2.manifest");
    std::fs::write(&p_a2, &m_a_v2).unwrap();
    std::fs::write(&p_b2, &m_b_v2).unwrap();

    let mut req2 = JobRequest::new(480, out_dir.clone());
    req2.depots = vec![
        DepotSpec {
            depot_id: 731,
            manifest_id: 2,
            manifest_path: p_a2,
            key_hex: hex(&KEY),
        },
        DepotSpec {
            depot_id: 732,
            manifest_id: 2,
            manifest_path: p_b2,
            key_hex: hex(&KEY),
        },
    ];
    req2.servers = ServerSource::Explicit(vec![Server::parse_explicit(&srv_addr).unwrap()]);
    let (tx2, d2) = drain_events();
    let r2 = omega_factor::run_job(req2, Control::new(4), tx2)
        .await
        .unwrap();
    let _ = d2.await.unwrap();
    assert!(r2.success(), "v2 failed: {r2:?}");
    assert!(
        !out_dir.join("gone.txt").exists(),
        "stale gone.txt must be pruned"
    );
    assert_eq!(
        std::fs::read(out_dir.join("moved.bin")).unwrap(),
        moved_bytes,
        "moved.bin owned by sibling depot must survive prune"
    );
    assert_eq!(
        std::fs::read(out_dir.join("new_a.bin")).unwrap(),
        new_a_bytes
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn end_game_hedging_routes_around_slow_straggler() {
    use std::time::Duration;

    let payload = pattern(77, 16_384);
    let (id, wire) = make_wire_chunk(&payload);
    let manifest_bytes = serialize_manifest(&[TestFile {
        name: "tail.bin".into(),
        content: payload.clone(),
        chunks: vec![(
            id,
            SteamAdler32::compute(&payload).0,
            payload.len() as u32,
            0,
        )],
    }]);

    let slow = MockServer::start().await;
    let fast = MockServer::start().await;
    Mock::given(method("GET"))
        .and(path(format!("/depot/{DEPOT_ID}/chunk/{id}")))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_bytes(wire.clone())
                .set_delay(Duration::from_secs(4)),
        )
        .mount(&slow)
        .await;
    Mock::given(method("GET"))
        .and(path(format!("/depot/{DEPOT_ID}/chunk/{id}")))
        .respond_with(ResponseTemplate::new(200).set_body_bytes(wire))
        .mount(&fast)
        .await;

    let dir = tempfile::tempdir().unwrap();
    let manifest_path = dir
        .path()
        .join(format!("{DEPOT_ID}_{MANIFEST_GID}.manifest"));
    std::fs::write(&manifest_path, &manifest_bytes).unwrap();
    let out_dir = dir.path().join("out");

    let mut req = JobRequest::new(480, out_dir.clone());
    req.depots = vec![DepotSpec {
        depot_id: DEPOT_ID,
        manifest_id: MANIFEST_GID,
        manifest_path,
        key_hex: hex(&KEY),
    }];
    req.servers = ServerSource::Explicit(vec![
        Server::parse_explicit(&format!("http://{}", slow.address())).unwrap(),
        Server::parse_explicit(&format!("http://{}", fast.address())).unwrap(),
    ]);

    let t0 = std::time::Instant::now();
    let (tx, drain) = drain_events();
    let report = omega_factor::run_job(req, Control::new(2), tx)
        .await
        .unwrap();
    let _ = drain.await.unwrap();
    let elapsed = t0.elapsed();

    assert!(report.success(), "hedged download failed: {report:?}");
    // Hedge fires at 1.5s default; slow server was 4s -> must finish < 3.0s!
    assert!(
        elapsed < Duration::from_secs(3),
        "hedging did not beat 4s slow server: {elapsed:?}"
    );
    assert_eq!(std::fs::read(out_dir.join("tail.bin")).unwrap(), payload);
}

#[tokio::test(flavor = "multi_thread")]
async fn completed_rerun_uses_stat_hint_and_validate_catches_tamper() {
    let (manifest_bytes, wires, expected) = build_fixture();
    let server = MockServer::start().await;
    mount_chunks(&server, &wires).await;

    let dir = tempfile::tempdir().unwrap();
    let manifest_path = dir
        .path()
        .join(format!("{DEPOT_ID}_{MANIFEST_GID}.manifest"));
    std::fs::write(&manifest_path, &manifest_bytes).unwrap();
    let out_dir = dir.path().join("out");

    let make_req = |verify: bool| {
        let mut req = JobRequest::new(480, out_dir.clone());
        req.depots = vec![DepotSpec {
            depot_id: DEPOT_ID,
            manifest_id: MANIFEST_GID,
            manifest_path: manifest_path.clone(),
            key_hex: hex(&KEY),
        }];
        req.verify = verify;
        req.servers = ServerSource::Explicit(vec![Server::parse_explicit(&format!(
            "http://{}",
            server.address()
        ))
        .unwrap()]);
        req
    };

    let (tx1, d1) = drain_events();
    let r1 = omega_factor::run_job(make_req(false), Control::new(4), tx1)
        .await
        .unwrap();
    let _ = d1.await.unwrap();
    assert!(r1.success());

    // Tamper data.bin while preserving exact length + mtime!
    let target = out_dir.join("data.bin");
    let orig_mtime = std::fs::metadata(&target).unwrap().modified().unwrap();
    let mut tampered = expected[1].1.clone();
    tampered[0] ^= 0xFF;
    {
        let f = std::fs::OpenOptions::new()
            .write(true)
            .open(&target)
            .unwrap();
        use std::io::Write;
        (&f).write_all(&tampered).unwrap();
        f.set_modified(orig_mtime).unwrap();
    }

    // Without -validate, stat hint skips unchanged (size + mtime match).
    let (tx2, d2) = drain_events();
    let r2 = omega_factor::run_job(make_req(false), Control::new(4), tx2)
        .await
        .unwrap();
    let _ = d2.await.unwrap();
    assert_eq!(r2.chunks_fetched, 0);
    assert_eq!(std::fs::read(&target).unwrap(), tampered);

    // With -validate, SHA-1 detects tamper and repairs data.bin!
    let (tx3, d3) = drain_events();
    let r3 = omega_factor::run_job(make_req(true), Control::new(4), tx3)
        .await
        .unwrap();
    let _ = d3.await.unwrap();
    assert!(r3.success());
    assert_eq!(r3.chunks_fetched, 1);
    assert_eq!(std::fs::read(&target).unwrap(), expected[1].1);

    // Journal was compacted cleanly on success (not growing unboundedly).
    let (records, _) = journal::replay(&out_dir.join(".omega/journal.log")).unwrap();
    assert_eq!(
        records.iter().filter(|r| r.kind == "job_finished").count(),
        1
    );
}

/// Build a one-chunk depot fixture served identically by two mock servers
/// with configurable delays.
fn hedge_fixture() -> (Vec<u8>, Vec<u8>, Vec<u8>) {
    let payload = pattern(77, 16_384);
    let (id, wire) = make_wire_chunk(&payload);
    let manifest = serialize_manifest(&[TestFile {
        name: "tail.bin".into(),
        content: payload.clone(),
        chunks: vec![(
            id,
            SteamAdler32::compute(&payload).0,
            payload.len() as u32,
            0,
        )],
    }]);
    (manifest, wire, payload)
}

#[tokio::test]
async fn terminal_save_keeps_the_filter_used_for_transfer() {
    for success in [false, true] {
        let dir = tempfile::tempdir().unwrap();
        let out = dir.path().join("out");
        let filter = dir.path().join("selection.txt");
        std::fs::write(&filter, "tail.bin\n").unwrap();
        let (manifest, wire, _) = hedge_fixture();
        let manifest_path = dir.path().join("input.manifest");
        std::fs::write(&manifest_path, manifest).unwrap();
        let server = MockServer::start().await;
        let mut req = JobRequest::new(480, out.clone());
        req.filelist = Some(filter.clone());
        req.depots.push(DepotSpec {
            depot_id: DEPOT_ID,
            manifest_id: MANIFEST_GID,
            manifest_path,
            key_hex: hex(&KEY),
        });
        req.servers = ServerSource::Explicit(vec![Server::parse_explicit(&server.uri()).unwrap()]);
        Mock::given(method("GET"))
            .respond_with(move |_: &wiremock::Request| {
                if success {
                    std::fs::remove_file(&filter).unwrap();
                    ResponseTemplate::new(200).set_body_bytes(wire.clone())
                } else {
                    std::fs::write(&filter, "regex:.*\n").unwrap();
                    ResponseTemplate::new(404)
                }
            })
            .expect(1)
            .mount(&server)
            .await;
        assert_eq!(run_offline(req).await.unwrap().success(), success);
        let spec = omega_factor::load_job_spec(&out).unwrap();
        assert_eq!(spec.status, if success { "completed" } else { "failed" });
        assert_eq!(
            std::fs::read_to_string(spec.request.filelist.unwrap()).unwrap(),
            "tail.bin\n"
        );
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn hedge_loser_completing_does_not_block_primary() {
    use std::time::Duration;
    // Primary (first server) would finish in ~2s; the hedge peer needs 8s.
    // The untried-host hedge delay is 1.5s, so a duplicate launches, but
    // the primary still wins the race at ~2s and the job must not wait
    // for the loser.
    let (manifest_bytes, wire, payload) = hedge_fixture();
    let primary = MockServer::start().await;
    let loser = MockServer::start().await;
    Mock::given(method("GET"))
        .and(path_regex(format!("/depot/{DEPOT_ID}/chunk/.*")))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_bytes(wire.clone())
                .set_delay(Duration::from_millis(2_000)),
        )
        .mount(&primary)
        .await;
    Mock::given(method("GET"))
        .and(path_regex(format!("/depot/{DEPOT_ID}/chunk/.*")))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_bytes(wire)
                .set_delay(Duration::from_secs(8)),
        )
        .mount(&loser)
        .await;

    let dir = tempfile::tempdir().unwrap();
    let manifest_path = dir
        .path()
        .join(format!("{DEPOT_ID}_{MANIFEST_GID}.manifest"));
    std::fs::write(&manifest_path, &manifest_bytes).unwrap();
    let out_dir = dir.path().join("out");

    let mut req = JobRequest::new(480, out_dir.clone());
    req.depots = vec![DepotSpec {
        depot_id: DEPOT_ID,
        manifest_id: MANIFEST_GID,
        manifest_path,
        key_hex: hex(&KEY),
    }];
    req.servers = ServerSource::Explicit(vec![
        Server::parse_explicit(&format!("http://{}", primary.address())).unwrap(),
        Server::parse_explicit(&format!("http://{}", loser.address())).unwrap(),
    ]);

    let t0 = std::time::Instant::now();
    let (tx, drain) = drain_events();
    let report = omega_factor::run_job(req, Control::new(4), tx)
        .await
        .unwrap();
    let _ = drain.await.unwrap();
    let elapsed = t0.elapsed();

    assert!(report.success(), "hedge race failed: {report:?}");
    assert!(
        elapsed < Duration::from_secs(5),
        "job waited on the losing hedge copy: {elapsed:?}"
    );
    assert_eq!(std::fs::read(out_dir.join("tail.bin")).unwrap(), payload);
}

#[tokio::test(flavor = "multi_thread")]
async fn hedging_fires_above_two_concurrent_fetches() {
    use omega_factor::types::{ChunkId, DepotId};
    use std::collections::HashMap;
    use std::sync::Arc;
    use std::time::Duration;

    // Slow first server (4s to headers) + instant second server, limit 8:
    // with the old `active_count() <= 2` gate, hedging could never fire
    // while 3 fetches were in flight. Slot-based gating must still rescue
    // whichever chunk landed on the slow host.
    let slow = MockServer::start().await;
    let fast = MockServer::start().await;
    Mock::given(method("GET"))
        .and(path_regex(format!("/depot/{DEPOT_ID}/chunk/.*")))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_bytes(b"x".repeat(4096))
                .set_delay(Duration::from_secs(4)),
        )
        .mount(&slow)
        .await;
    Mock::given(method("GET"))
        .and(path_regex(format!("/depot/{DEPOT_ID}/chunk/.*")))
        .respond_with(ResponseTemplate::new(200).set_body_bytes(b"x".repeat(4096)))
        .mount(&fast)
        .await;

    let fetcher = Arc::new(omega_factor::fetcher::SmartFetcher::new_configured(
        omega_factor::fetcher::build_client(None).unwrap(),
        vec![
            Server::parse_explicit(&format!("http://{}", slow.address())).unwrap(),
            Server::parse_explicit(&format!("http://{}", fast.address())).unwrap(),
        ],
        480,
        Control::new(8),
        HashMap::new(),
        None,
        true,
    ));

    let t0 = std::time::Instant::now();
    let mut handles = Vec::new();
    for i in 1..=3u8 {
        let f = fetcher.clone();
        handles.push(tokio::spawn(async move {
            f.fetch_chunk_ex(DepotId(DEPOT_ID), &ChunkId([i; 20])).await
        }));
    }
    for h in handles {
        let res = h.await.unwrap().expect("chunk fetch succeeds");
        assert_eq!(res.len(), 4096);
    }
    let elapsed = t0.elapsed();
    assert!(
        elapsed < Duration::from_secs(3),
        "hedging did not fire at limit 8 with 3 fetches in flight: {elapsed:?}"
    );
    // Duplicate/loser bytes are counted at receive time.
    assert!(fetcher.wire_bytes() >= 4096);
}

#[test]
fn stdin_eof_cancels_job_and_preserves_resume_state() {
    use std::process::{Command, Stdio};
    use std::time::{Duration, Instant};

    // Machine mode with stdin already at EOF (embedding app gone): the
    // worker must cancel promptly, exit 2, and leave journal/job-spec
    // state that find_incomplete_jobs can discover for a later resume.
    let (manifest_bytes, _wires, _expected) = build_fixture();

    let dir = tempfile::tempdir().unwrap();
    let manifest_path = dir
        .path()
        .join(format!("{DEPOT_ID}_{MANIFEST_GID}.manifest"));
    std::fs::write(&manifest_path, &manifest_bytes).unwrap();
    let out_dir = dir.path().join("out");

    // Spawn the binary against a TCP blackhole: connect succeeds (kernel),
    // no response ever arrives, so without stdin-EOF cancellation this
    // job would hang until attempt deadlines exhaust every server.
    let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
    let addr = listener.local_addr().unwrap();

    let t0 = Instant::now();
    let mut child = Command::new(env!("CARGO_BIN_EXE_omega_factor"))
        .args([
            "--machine",
            "-app",
            "480",
            "-depot",
            &DEPOT_ID.to_string(),
            "-manifest",
            &MANIFEST_GID.to_string(),
            "-manifestfile",
            manifest_path.to_str().unwrap(),
            "-depotkey",
            &hex(&KEY),
            "-dir",
            out_dir.to_str().unwrap(),
            "-cdn-server",
            &format!("http://{addr}"),
        ])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .expect("worker spawns");

    let status = loop {
        if let Some(s) = child.try_wait().expect("poll child") {
            break s;
        }
        if t0.elapsed() > Duration::from_secs(10) {
            let _ = child.kill();
            panic!("worker did not exit promptly after stdin EOF");
        }
        std::thread::sleep(Duration::from_millis(50));
    };

    assert_eq!(status.code(), Some(2), "cancelled job must exit 2");
    assert!(t0.elapsed() < Duration::from_secs(8));
    let incomplete = omega_factor::find_incomplete_jobs(&out_dir);
    assert_eq!(incomplete.len(), 1);
    assert_eq!(incomplete[0].depot_id, DEPOT_ID);
    let spec = omega_factor::load_job_spec(&out_dir).unwrap();
    assert_eq!(spec.status, "failed");
}

fn empty_request(
    root: &std::path::Path,
    out: &std::path::Path,
    depot: u32,
    gid: u64,
    names: &[&str],
) -> JobRequest {
    let manifest_path = root.join(format!("{depot}_{gid}.manifest"));
    let files: Vec<_> = names
        .iter()
        .map(|name| TestFile {
            name: (*name).into(),
            content: Vec::new(),
            chunks: Vec::new(),
        })
        .collect();
    std::fs::write(&manifest_path, serialize_manifest_for(&files, depot, gid)).unwrap();
    let mut req = JobRequest::new(480, out.to_path_buf());
    req.depots = vec![DepotSpec {
        depot_id: depot,
        manifest_id: gid,
        manifest_path,
        key_hex: hex(&KEY),
    }];
    req
}

async fn run_offline(req: JobRequest) -> omega_factor::Result<omega_factor::JobReport> {
    let (tx, drain) = drain_events();
    let result = omega_factor::run_job(req, Control::new(2), tx).await;
    drain.await.unwrap();
    result
}

#[tokio::test(flavor = "multi_thread")]
async fn filtered_verify_cannot_promote_a_different_build() {
    let dir = tempfile::tempdir().unwrap();
    let out = dir.path().join("install");
    let mut req = empty_request(dir.path(), &out, 100, 10, &["keep", "other"]);
    assert!(run_offline(req.clone()).await.unwrap().success());
    let list = dir.path().join("files.txt");
    std::fs::write(&list, "keep\n").unwrap();
    req.filelist = Some(list.clone());
    req.verify = true;
    assert!(run_offline(req).await.unwrap().success());
    let job = out.join(".omega/job.json");
    let before = std::fs::read(&job).unwrap();
    let mut update = empty_request(dir.path(), &out, 100, 11, &["keep", "added"]);
    update.verify = true;
    update.filelist = Some(list);
    let err = run_offline(update.clone()).await.unwrap_err();
    assert!(err.to_string().contains("selective repair"));
    assert_eq!(before, std::fs::read(job).unwrap());
    assert_eq!(
        omega_factor::depot_config::DepotConfig::load(&out).depots[&100].manifest_id,
        10
    );
    update.filelist = None;
    assert!(run_offline(update).await.unwrap().success());
    assert!(out.join("added").exists());
}

#[tokio::test(flavor = "multi_thread")]
async fn selective_updates_defer_deletions_until_a_full_reconciliation() {
    let dir = tempfile::tempdir().unwrap();
    let out = dir.path().join("install");
    assert!(run_offline(empty_request(
        dir.path(),
        &out,
        100,
        10,
        &["keep.txt", "old.txt"]
    ))
    .await
    .unwrap()
    .success());
    let filelist = dir.path().join("selection.txt");
    std::fs::write(&filelist, "keep.txt\n").unwrap();
    let mut selective = empty_request(dir.path(), &out, 100, 11, &["keep.txt"]);
    selective.filelist = Some(filelist);
    assert!(run_offline(selective).await.unwrap().success());
    assert!(out.join("old.txt").exists());
    let state = omega_factor::depot_config::DepotConfig::load(&out);
    assert!(state.depots[&100]
        .pending_prune
        .iter()
        .any(|p| p == "old.txt"));
    for path in [
        out.join(".DepotDownloader/100_10.manifest"),
        out.join(".DepotDownloader/manifests/100_10.manifest"),
    ] {
        let _ = std::fs::remove_file(path);
    }
    assert!(
        run_offline(empty_request(dir.path(), &out, 100, 11, &["keep.txt"]))
            .await
            .unwrap()
            .success()
    );
    assert!(!out.join("old.txt").exists());
}

#[cfg(target_os = "linux")]
#[tokio::test(flavor = "multi_thread")]
async fn changing_a_parent_during_download_cannot_redirect_the_commit() {
    struct SwapParent {
        install: PathBuf,
        outside: PathBuf,
        wire: Vec<u8>,
    }
    impl wiremock::Respond for SwapParent {
        fn respond(&self, _: &wiremock::Request) -> ResponseTemplate {
            std::fs::rename(self.install.join("assets"), self.install.join("retired")).unwrap();
            std::os::unix::fs::symlink(&self.outside, self.install.join("assets")).unwrap();
            ResponseTemplate::new(200).set_body_bytes(self.wire.clone())
        }
    }
    let dir = tempfile::tempdir().unwrap();
    let out = dir.path().join("install");
    let outside = dir.path().join("outside");
    std::fs::create_dir(&outside).unwrap();
    std::fs::write(outside.join("app.bin"), b"keep me").unwrap();
    let data = b"new content".to_vec();
    let (id, wire) = make_wire_chunk(&data);
    let manifest_path = dir.path().join("swap.manifest");
    std::fs::write(
        &manifest_path,
        serialize_manifest(&[TestFile {
            name: "assets/app.bin".into(),
            chunks: vec![(id, SteamAdler32::compute(&data).0, data.len() as u32, 0)],
            content: data,
        }]),
    )
    .unwrap();
    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .respond_with(SwapParent {
            install: out.clone(),
            outside: outside.clone(),
            wire,
        })
        .mount(&server)
        .await;
    let mut req = JobRequest::new(480, out.clone());
    req.depots = vec![DepotSpec {
        depot_id: DEPOT_ID,
        manifest_id: MANIFEST_GID,
        manifest_path,
        key_hex: hex(&KEY),
    }];
    req.servers = ServerSource::Explicit(vec![Server::parse_explicit(&format!(
        "http://{}",
        server.address()
    ))
    .unwrap()]);
    assert!(
        !run_offline(req).await.unwrap().success(),
        "claimed success after destination changed"
    );
    assert_eq!(std::fs::read(outside.join("app.bin")).unwrap(), b"keep me");
    assert!(out
        .join(format!(".omega/staging/{DEPOT_ID}/0.part"))
        .exists());
}

#[tokio::test(flavor = "multi_thread")]
async fn a_path_error_cancels_paused_sibling_file_tasks() {
    let dir = tempfile::tempdir().unwrap();
    let out = dir.path().join("install");
    let data = b"waiting for a network permit".to_vec();
    let (id, _) = make_wire_chunk(&data);
    let manifest_path = dir.path().join("bad-path.manifest");
    std::fs::write(
        &manifest_path,
        serialize_manifest(&[
            TestFile {
                name: "waiting.bin".into(),
                chunks: vec![(id, SteamAdler32::compute(&data).0, data.len() as u32, 0)],
                content: data,
            },
            TestFile {
                name: "../escape.txt".into(),
                chunks: Vec::new(),
                content: Vec::new(),
            },
        ]),
    )
    .unwrap();
    let mut req = JobRequest::new(480, out);
    req.depots = vec![DepotSpec {
        depot_id: DEPOT_ID,
        manifest_id: MANIFEST_GID,
        manifest_path,
        key_hex: hex(&KEY),
    }];
    req.servers =
        ServerSource::Explicit(vec![Server::parse_explicit("http://127.0.0.1:9").unwrap()]);
    let control = Control::new(1);
    control.set_paused(true);
    let (tx, drain) = drain_events();
    let result = tokio::time::timeout(
        std::time::Duration::from_secs(2),
        omega_factor::run_job(req, control, tx),
    )
    .await
    .expect("path error hung behind paused sibling")
    .unwrap();
    drain.await.unwrap();
    assert!(!result.success());
}

#[tokio::test(flavor = "multi_thread")]
async fn proxied_resume_requires_explicit_permission_to_go_direct() {
    let dir = tempfile::tempdir().unwrap();
    let out = dir.path().join("install");
    let mut req = empty_request(dir.path(), &out, 731, 10, &["ok.txt"]);
    req.proxy = Some("socks5h://127.0.0.1:9".into());
    assert!(run_offline(req).await.unwrap().success());
    let before = std::fs::read(out.join(".omega/job.json")).unwrap();
    let args = [
        "resume",
        "-dir",
        out.to_str().unwrap(),
        "-depotkey",
        &hex(&KEY),
    ];
    let denied = std::process::Command::new(env!("CARGO_BIN_EXE_omega_factor"))
        .args(args)
        .output()
        .unwrap();
    assert!(
        !denied.status.success(),
        "silently resumed a proxied job directly"
    );
    assert_eq!(std::fs::read(out.join(".omega/job.json")).unwrap(), before);
    let allowed = std::process::Command::new(env!("CARGO_BIN_EXE_omega_factor"))
        .args(args)
        .arg("-allow-direct-resume")
        .output()
        .unwrap();
    assert!(
        allowed.status.success(),
        "{}",
        String::from_utf8_lossy(&allowed.stderr)
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn cancellation_interrupts_an_unresponsive_token_broker() {
    struct StalledBroker(std::sync::Arc<tokio::sync::Notify>);
    impl omega_factor::TokenBroker for StalledBroker {
        fn get_token(&self, _: u32, _: u32, _: &str) -> omega_factor::session::TokenFuture<'_> {
            Box::pin(async move {
                self.0.notify_one();
                std::future::pending().await
            })
        }
    }
    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .respond_with(ResponseTemplate::new(403))
        .mount(&server)
        .await;
    let control = Control::new(1);
    let entered = std::sync::Arc::new(tokio::sync::Notify::new());
    let fetcher = omega_factor::fetcher::SmartFetcher::new_configured(
        omega_factor::fetcher::build_client(None).unwrap(),
        vec![Server::parse_explicit(&format!("http://{}", server.address())).unwrap()],
        480,
        control.clone(),
        Default::default(),
        Some(std::sync::Arc::new(StalledBroker(entered.clone()))),
        false,
    );
    let fetch = tokio::spawn(async move {
        fetcher
            .fetch_chunk_ex(omega_factor::types::DepotId(731), &ChunkId([7; 20]))
            .await
    });
    tokio::time::timeout(std::time::Duration::from_secs(2), entered.notified())
        .await
        .unwrap();
    control.cancel();
    let result = tokio::time::timeout(std::time::Duration::from_millis(500), fetch)
        .await
        .expect("cancel did not interrupt token minting")
        .unwrap();
    assert!(matches!(result, Err(omega_factor::FetchError::Cancelled)));
}

#[cfg(unix)]
#[tokio::test(flavor = "multi_thread")]
async fn private_journal_and_staging_links_cannot_modify_outside_files() {
    for staging in [false, true] {
        let dir = tempfile::tempdir().unwrap();
        let out = dir.path().join("install");
        let outside = dir.path().join("precious.txt");
        std::fs::write(&outside, b"keep me").unwrap();
        let linked = if staging {
            out.join(format!(".omega/staging/{DEPOT_ID}/0.part"))
        } else {
            out.join(".omega/journal.log")
        };
        std::fs::create_dir_all(linked.parent().unwrap()).unwrap();
        if staging {
            std::fs::hard_link(&outside, &linked).unwrap();
        } else {
            std::os::unix::fs::symlink(&outside, &linked).unwrap();
        }
        let (manifest_bytes, _, _) = build_fixture();
        let manifest_path = dir.path().join("links.manifest");
        std::fs::write(&manifest_path, manifest_bytes).unwrap();
        let mut req = JobRequest::new(480, out);
        req.depots = vec![DepotSpec {
            depot_id: DEPOT_ID,
            manifest_id: MANIFEST_GID,
            manifest_path,
            key_hex: hex(&KEY),
        }];
        req.servers =
            ServerSource::Explicit(vec![Server::parse_explicit("http://127.0.0.1:9").unwrap()]);
        let result = run_offline(req).await;
        assert!(result.is_err() || !result.unwrap().success());
        assert_eq!(std::fs::read(outside).unwrap(), b"keep me");
    }
}

#[cfg(unix)]
#[tokio::test(flavor = "multi_thread")]
async fn aliased_destinations_in_one_manifest_are_rejected() {
    let dir = tempfile::tempdir().unwrap();
    let out = dir.path().join("install");
    std::fs::create_dir_all(out.join("real")).unwrap();
    std::os::unix::fs::symlink("real", out.join("alias")).unwrap();
    let req = empty_request(
        dir.path(),
        &out,
        731,
        10,
        &["alias/same.bin", "real/same.bin"],
    );
    assert!(run_offline(req).await.is_err());
    assert!(!out.join("real/same.bin").exists());
}

#[tokio::test(flavor = "multi_thread")]
async fn subset_resume_preserves_completed_sibling_overlay_precedence() {
    let dir = tempfile::tempdir().unwrap();
    let out = dir.path().join("install");
    let old = b"older shared content".to_vec();
    let new = b"newer shared content".to_vec();
    let extra = b"previously failed content".to_vec();
    let (old_id, _) = make_wire_chunk(&old);
    let (new_id, new_wire) = make_wire_chunk(&new);
    let (extra_id, extra_wire) = make_wire_chunk(&extra);
    let file = |name: &str, data: Vec<u8>, id| TestFile {
        name: name.into(),
        chunks: vec![(id, SteamAdler32::compute(&data).0, data.len() as u32, 0)],
        content: data,
    };
    let a_path = dir.path().join("a.manifest");
    let b_path = dir.path().join("b.manifest");
    std::fs::write(
        &a_path,
        serialize_manifest_for(
            &[
                file("shared.bin", old, old_id),
                file("extra.bin", extra.clone(), extra_id),
            ],
            731,
            10,
        ),
    )
    .unwrap();
    std::fs::write(
        &b_path,
        serialize_manifest_for(&[file("shared.bin", new.clone(), new_id)], 732, 20),
    )
    .unwrap();
    let server = MockServer::start().await;
    Mock::given(path(format!("/depot/731/chunk/{old_id}")))
        .respond_with(ResponseTemplate::new(500))
        .expect(0)
        .mount(&server)
        .await;
    Mock::given(path(format!("/depot/732/chunk/{new_id}")))
        .respond_with(ResponseTemplate::new(200).set_body_bytes(new_wire))
        .mount(&server)
        .await;
    let mut req = JobRequest::new(480, out.clone());
    req.depots = vec![
        DepotSpec {
            depot_id: 731,
            manifest_id: 10,
            manifest_path: a_path,
            key_hex: hex(&KEY),
        },
        DepotSpec {
            depot_id: 732,
            manifest_id: 20,
            manifest_path: b_path,
            key_hex: hex(&KEY),
        },
    ];
    req.servers = ServerSource::Explicit(vec![Server::parse_explicit(&format!(
        "http://{}",
        server.address()
    ))
    .unwrap()]);
    assert!(!run_offline(req.clone()).await.unwrap().success());
    assert_eq!(std::fs::read(out.join("shared.bin")).unwrap(), new);
    assert_eq!(omega_factor::find_incomplete_jobs(&out).len(), 1);
    Mock::given(path(format!("/depot/731/chunk/{extra_id}")))
        .respond_with(ResponseTemplate::new(200).set_body_bytes(extra_wire))
        .mount(&server)
        .await;
    req.depots.truncate(1);
    assert!(run_offline(req).await.unwrap().success());
    assert_eq!(std::fs::read(out.join("shared.bin")).unwrap(), new);
    assert_eq!(std::fs::read(out.join("extra.bin")).unwrap(), extra);
}

#[cfg(unix)]
#[tokio::test(flavor = "multi_thread")]
async fn failed_prune_can_resume_after_the_new_manifest_was_committed() {
    let dir = tempfile::tempdir().unwrap();
    let out = dir.path().join("install");
    let first = empty_request(dir.path(), &out, 731, 10, &["assets/old.txt"]);
    assert!(run_offline(first).await.unwrap().success());
    let outside = dir.path().join("outside");
    std::fs::create_dir(&outside).unwrap();
    std::fs::write(outside.join("old.txt"), b"do not delete").unwrap();
    std::fs::rename(out.join("assets"), out.join("retired")).unwrap();
    std::os::unix::fs::symlink(&outside, out.join("assets")).unwrap();
    let update = empty_request(dir.path(), &out, 731, 11, &["current.txt"]);
    assert!(!run_offline(update.clone()).await.unwrap().success());
    assert_eq!(
        omega_factor::depot_config::DepotConfig::load(&out).depots[&731].manifest_id,
        11
    );
    assert_eq!(omega_factor::find_incomplete_jobs(&out).len(), 1);
    assert_eq!(
        std::fs::read(outside.join("old.txt")).unwrap(),
        b"do not delete"
    );
    // Old manifests are no longer available: recovery must use the durable
    // pending deletions, not depend on re-discovering a previous GID.
    std::fs::remove_file(out.join(".DepotDownloader/731_10.manifest")).unwrap();
    std::fs::remove_file(out.join(".DepotDownloader/manifests/731_10.manifest")).unwrap();
    std::fs::remove_file(out.join("assets")).unwrap();
    std::fs::rename(out.join("retired"), out.join("assets")).unwrap();
    assert!(run_offline(update).await.unwrap().success());
    assert!(!out.join("assets/old.txt").exists());
    assert!(out.join("current.txt").is_file());
    assert!(omega_factor::find_incomplete_jobs(&out).is_empty());
}

#[tokio::test(flavor = "multi_thread")]
async fn a_second_worker_cannot_mutate_a_busy_installation() {
    let dir = tempfile::tempdir().unwrap();
    let out = dir.path().join("install");
    let (bytes, _, _) = build_fixture();
    let manifest_path = dir.path().join("busy.manifest");
    std::fs::write(&manifest_path, bytes).unwrap();
    let mut req = JobRequest::new(480, out.clone());
    req.depots = vec![DepotSpec {
        depot_id: DEPOT_ID,
        manifest_id: MANIFEST_GID,
        manifest_path,
        key_hex: hex(&KEY),
    }];
    req.servers =
        ServerSource::Explicit(vec![Server::parse_explicit("http://127.0.0.1:9").unwrap()]);
    let control = Control::new(1);
    control.set_paused(true);
    let (tx, mut rx) = mpsc::channel(4096);
    let worker_control = control.clone();
    let worker = tokio::spawn(async move { omega_factor::run_job(req, worker_control, tx).await });
    tokio::time::timeout(std::time::Duration::from_secs(5), async {
        while let Some(event) = rx.recv().await {
            if matches!(event, OmegaEvent::DepotStarted { .. }) {
                break;
            }
        }
    })
    .await
    .expect("first worker did not start");
    let before = std::fs::read(out.join(".omega/job.json")).unwrap();
    // Exercise the actual process lock, not just another task in this runtime.
    let rejected = std::process::Command::new(env!("CARGO_BIN_EXE_omega_factor"))
        .args([
            "resume",
            "-dir",
            out.to_str().unwrap(),
            "-depotkey",
            &hex(&KEY),
        ])
        .output()
        .unwrap();
    assert!(!rejected.status.success());
    assert!(String::from_utf8_lossy(&rejected.stderr).contains("install_busy"));
    assert_eq!(std::fs::read(out.join(".omega/job.json")).unwrap(), before);
    control.cancel();
    while rx.recv().await.is_some() {}
    assert!(!worker.await.unwrap().unwrap().success());
    let next = empty_request(dir.path(), &out, DEPOT_ID, MANIFEST_GID + 1, &["ok.txt"]);
    assert!(
        run_offline(next).await.unwrap().success(),
        "lock was not released after cancellation"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn duplicate_depot_ids_are_rejected_without_creating_state() {
    let dir = tempfile::tempdir().unwrap();
    let out = dir.path().join("install");
    let mut req = empty_request(dir.path(), &out, 731, 10, &["ok.txt"]);
    req.depots.push(req.depots[0].clone());
    assert!(run_offline(req).await.is_err());
    assert!(!out.exists());
}

#[cfg(unix)]
#[tokio::test(flavor = "multi_thread")]
async fn content_cannot_alias_a_private_namespace() {
    let dir = tempfile::tempdir().unwrap();
    let out = dir.path().join("install");
    std::fs::create_dir_all(out.join(".omega")).unwrap();
    std::os::unix::fs::symlink(".omega", out.join("assets")).unwrap();
    let req = empty_request(dir.path(), &out, 731, 10, &["assets/journal.log"]);
    assert!(!run_offline(req).await.unwrap().success());
    assert_eq!(omega_factor::find_incomplete_jobs(&out).len(), 1);
}

#[tokio::test(flavor = "multi_thread")]
async fn failed_metadata_commit_remains_discoverable_and_can_resume() {
    struct BreakConfig {
        path: PathBuf,
        wire: Vec<u8>,
    }
    impl wiremock::Respond for BreakConfig {
        fn respond(&self, _: &wiremock::Request) -> ResponseTemplate {
            std::fs::remove_file(&self.path).unwrap();
            std::fs::create_dir(&self.path).unwrap();
            ResponseTemplate::new(200).set_body_bytes(self.wire.clone())
        }
    }
    let dir = tempfile::tempdir().unwrap();
    let out = dir.path().join("install");
    let content = b"downloaded before metadata failure".to_vec();
    let (id, wire) = make_wire_chunk(&content);
    let manifest_path = dir.path().join("commit.manifest");
    std::fs::write(
        &manifest_path,
        serialize_manifest(&[TestFile {
            name: "app.bin".into(),
            content: content.clone(),
            chunks: vec![(
                id,
                SteamAdler32::compute(&content).0,
                content.len() as u32,
                0,
            )],
        }]),
    )
    .unwrap();
    let server = MockServer::start().await;
    let config = out.join(".DepotDownloader/depot.json");
    Mock::given(method("GET"))
        .respond_with(BreakConfig {
            path: config.clone(),
            wire,
        })
        .mount(&server)
        .await;
    let mut req = JobRequest::new(480, out.clone());
    req.depots = vec![DepotSpec {
        depot_id: DEPOT_ID,
        manifest_id: MANIFEST_GID,
        manifest_path,
        key_hex: hex(&KEY),
    }];
    req.servers = ServerSource::Explicit(vec![Server::parse_explicit(&format!(
        "http://{}",
        server.address()
    ))
    .unwrap()]);
    let failed = run_offline(req.clone()).await.unwrap();
    assert!(!failed.success());
    let incomplete = omega_factor::find_incomplete_jobs(&out);
    assert_eq!(
        incomplete.len(),
        1,
        "metadata failure disappeared from recovery"
    );
    assert_eq!(incomplete[0].depot_id, DEPOT_ID);
    std::fs::remove_dir(config).unwrap();
    let resumed = run_offline(req).await.unwrap();
    assert!(resumed.success());
    assert_eq!(resumed.wire_bytes, 0);
    assert!(omega_factor::find_incomplete_jobs(&out).is_empty());
}

#[tokio::test(flavor = "multi_thread")]
async fn native_ownership_prunes_safely_without_trusting_the_delta_cache() {
    let dir = tempfile::tempdir().unwrap();
    for damage in ["wrong-depot", "wrong-gid", "wrong-paths", "missing"] {
        let out = dir.path().join(damage);
        assert!(run_offline(empty_request(
            dir.path(),
            &out,
            731,
            10,
            &["keep.txt", "obsolete.txt"]
        ))
        .await
        .unwrap()
        .success());
        std::fs::write(out.join("precious.txt"), b"user data").unwrap();
        let wrong = serialize_manifest_for(
            &[TestFile {
                name: "precious.txt".into(),
                content: Vec::new(),
                chunks: Vec::new(),
            }],
            if damage == "wrong-depot" { 733 } else { 731 },
            if damage == "wrong-gid" { 999 } else { 10 },
        );
        for path in [
            out.join(".DepotDownloader/731_10.manifest"),
            out.join(".DepotDownloader/manifests/731_10.manifest"),
        ] {
            if damage == "missing" {
                std::fs::remove_file(path).unwrap();
            } else {
                std::fs::write(path, &wrong).unwrap();
            }
        }
        let result = run_offline(empty_request(dir.path(), &out, 731, 11, &["keep.txt"])).await;
        assert_eq!(
            std::fs::read(out.join("precious.txt")).unwrap(),
            b"user data",
            "{damage}"
        );
        assert!(result.unwrap().success(), "{damage}");
        assert!(
            !out.join("obsolete.txt").exists(),
            "lost persisted deletion candidates when cache was {damage}"
        );
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn mismatched_legacy_cache_cannot_authorize_pruning_a_siblings_file() {
    let dir = tempfile::tempdir().unwrap();
    let out = dir.path().join("install");
    let mut initial = empty_request(dir.path(), &out, 731, 10, &["a.txt", "shared.txt"]);
    initial
        .depots
        .extend(empty_request(dir.path(), &out, 732, 20, &["shared.txt"]).depots);
    assert!(run_offline(initial).await.unwrap().success());
    let config = out.join(".DepotDownloader/depot.json");
    let mut state: serde_json::Value =
        serde_json::from_slice(&std::fs::read(&config).unwrap()).unwrap();
    state["depots"]["732"]
        .as_object_mut()
        .unwrap()
        .remove("files");
    std::fs::write(&config, serde_json::to_vec(&state).unwrap()).unwrap();
    // A valid manifest, but for a different depot/GID, cached under B's name.
    let wrong = serialize_manifest_for(
        &[TestFile {
            name: "unrelated.txt".into(),
            content: Vec::new(),
            chunks: Vec::new(),
        }],
        733,
        30,
    );
    for path in [
        out.join(".DepotDownloader/732_20.manifest"),
        out.join(".DepotDownloader/manifests/732_20.manifest"),
    ] {
        std::fs::write(path, &wrong).unwrap();
    }
    let result = run_offline(empty_request(dir.path(), &out, 731, 11, &["a.txt"])).await;
    assert!(
        out.join("shared.txt").exists(),
        "mismatched cache allowed deleting the unrequested sibling's file"
    );
    let error = result.unwrap_err().to_string();
    assert!(
        error.contains("732") && error.contains("20") && error.contains("metadata"),
        "{error}"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn broken_legacy_sibling_reports_how_to_recover_without_losing_ownership() {
    let dir = tempfile::tempdir().unwrap();
    for missing_key in [false, true] {
        let out = dir.path().join(if missing_key {
            "bad-key"
        } else {
            "missing-manifest"
        });
        let mut initial = empty_request(dir.path(), &out, 731, 10, &["a.txt"]);
        initial
            .depots
            .extend(empty_request(dir.path(), &out, 732, 20, &["shared.txt"]).depots);
        assert!(run_offline(initial).await.unwrap().success());
        let path = out.join(".DepotDownloader/depot.json");
        let mut state: serde_json::Value =
            serde_json::from_slice(&std::fs::read(&path).unwrap()).unwrap();
        state["depots"]["732"]
            .as_object_mut()
            .unwrap()
            .remove("files");
        if missing_key {
            state["depots"]["732"]["depot_key"] = serde_json::json!("invalid");
        } else {
            std::fs::remove_file(out.join(".DepotDownloader/732_20.manifest")).unwrap();
            std::fs::remove_file(out.join(".DepotDownloader/manifests/732_20.manifest")).unwrap();
        }
        let legacy_state = serde_json::to_vec(&state).unwrap();
        std::fs::write(&path, &legacy_state).unwrap();
        let mut update = empty_request(dir.path(), &out, 731, 11, &["new.txt"]);
        update.verify = true;
        let error = run_offline(update).await.unwrap_err().to_string();
        assert!(
            error.contains("732")
                && error.contains("20")
                && error.to_lowercase().contains("verify"),
            "unhelpful recovery diagnostic: {error}"
        );
        assert_eq!(std::fs::read(&path).unwrap(), legacy_state);
        assert!(!out.join("new.txt").exists());
        let mut recovery = empty_request(dir.path(), &out, 731, 11, &["new.txt"]);
        recovery
            .depots
            .extend(empty_request(dir.path(), &out, 732, 20, &["shared.txt"]).depots);
        recovery.verify = true;
        assert!(run_offline(recovery).await.unwrap().success());
        assert!(
            omega_factor::depot_config::DepotConfig::load(&out).depots[&732]
                .files
                .is_some()
        );
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn unknown_legacy_depots_defer_destructive_pruning() {
    let dir = tempfile::tempdir().unwrap();
    let out = dir.path().join("install");
    let first = empty_request(dir.path(), &out, 731, 10, &["shared.txt"]);
    assert!(run_offline(first).await.unwrap().success());
    let legacy = empty_request(dir.path(), &out, 732, 20, &["shared.txt"]);
    std::fs::copy(
        &legacy.depots[0].manifest_path,
        out.join(".DepotDownloader/732_20.manifest"),
    )
    .unwrap();
    let update = empty_request(dir.path(), &out, 731, 11, &["a.txt"]);
    assert!(run_offline(update).await.unwrap().success());
    assert!(
        out.join("shared.txt").exists(),
        "pruned a path without knowing legacy sibling ownership"
    );
    assert!(
        !omega_factor::depot_config::DepotConfig::load(&out).depots[&731]
            .pending_prune
            .is_empty()
    );
}

#[cfg(unix)]
#[tokio::test(flavor = "multi_thread")]
async fn aliases_to_new_directories_cannot_hide_duplicate_destinations() {
    let dir = tempfile::tempdir().unwrap();
    for nested in [false, true] {
        let out = dir.path().join(if nested { "nested" } else { "simple" });
        std::fs::create_dir(&out).unwrap();
        std::os::unix::fs::symlink(if nested { "via/new" } else { "real" }, out.join("alias"))
            .unwrap();
        if nested {
            std::os::unix::fs::symlink("real", out.join("via")).unwrap();
        }
        let names: &[&str] = if nested {
            &["alias/shared.txt", "via/new/shared.txt", "real/probe.txt"]
        } else {
            &["alias/shared.txt", "real/shared.txt"]
        };
        let req = empty_request(dir.path(), &out, 731, 10, names);
        let result = run_offline(req).await;
        assert!(
            result.is_err(),
            "accepted aliased destinations after creating the target parent (nested={nested})"
        );
        assert!(result
            .unwrap_err()
            .to_string()
            .contains("duplicate aliased destination"));
        assert!(!out
            .join(if nested {
                "real/new/shared.txt"
            } else {
                "real/shared.txt"
            })
            .exists());
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn updating_one_depot_does_not_recreate_or_repair_sibling_directories() {
    let dir = tempfile::tempdir().unwrap();
    for obstructed in [false, true] {
        let out = dir
            .path()
            .join(if obstructed { "obstructed" } else { "missing" });
        let mut initial = empty_request(
            dir.path(),
            &out,
            731,
            10,
            &["a.txt", "optional/deep/old-a.txt"],
        );
        initial
            .depots
            .extend(empty_request(dir.path(), &out, 732, 20, &["optional/deep/b.txt"]).depots);
        assert!(run_offline(initial).await.unwrap().success());
        std::fs::remove_dir_all(out.join("optional")).unwrap();
        if obstructed {
            std::fs::write(out.join("optional"), b"leave this alone").unwrap();
        }
        let update = empty_request(dir.path(), &out, 731, 11, &["new.txt"]);
        assert!(run_offline(update).await.unwrap().success());
        assert!(out.join("new.txt").exists());
        assert!(
            !out.join("optional").is_dir(),
            "planning recreated unrequested sibling directories"
        );
        if obstructed {
            assert_eq!(
                std::fs::read(out.join("optional")).unwrap(),
                b"leave this alone"
            );
        }
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn updating_one_depot_preserves_files_of_an_unrequested_installed_depot() {
    let dir = tempfile::tempdir().unwrap();
    let out = dir.path().join("install");
    let mut initial = empty_request(dir.path(), &out, 731, 10, &["shared.txt", "a.txt"]);
    let sibling = empty_request(dir.path(), &out, 732, 20, &["shared.txt", "b.txt"]);
    initial.depots.extend(sibling.depots);
    assert!(run_offline(initial).await.unwrap().success());
    let update = empty_request(dir.path(), &out, 731, 11, &["a.txt"]);
    assert!(run_offline(update).await.unwrap().success());
    assert!(
        out.join("shared.txt").is_file(),
        "deleted an unrequested depot's file"
    );
    let verify = empty_request(dir.path(), &out, 732, 20, &["shared.txt", "b.txt"]);
    assert_eq!(run_offline(verify).await.unwrap().wire_bytes, 0);
}

#[cfg(unix)]
#[tokio::test(flavor = "multi_thread")]
async fn pruning_an_old_directory_alias_preserves_the_new_destination() {
    let dir = tempfile::tempdir().unwrap();
    let out = dir.path().join("install");
    std::fs::create_dir_all(out.join("real")).unwrap();
    std::os::unix::fs::symlink("real", out.join("alias")).unwrap();
    let first = empty_request(dir.path(), &out, 731, 10, &["alias/shared.bin"]);
    assert!(run_offline(first).await.unwrap().success());
    let next = empty_request(dir.path(), &out, 731, 11, &["real/shared.bin"]);
    assert!(run_offline(next).await.unwrap().success());
    assert!(
        out.join("real/shared.bin").is_file(),
        "pruning an alias deleted the retained destination"
    );
}

#[cfg(unix)]
#[tokio::test(flavor = "multi_thread")]
async fn private_state_directory_symlinks_are_rejected_before_writing() {
    for namespace in [".omega", ".DepotDownloader"] {
        let dir = tempfile::tempdir().unwrap();
        let out = dir.path().join("install");
        let outside = dir.path().join("outside");
        std::fs::create_dir_all(&out).unwrap();
        std::fs::create_dir_all(&outside).unwrap();
        std::os::unix::fs::symlink(&outside, out.join(namespace)).unwrap();
        let req = empty_request(dir.path(), &out, 731, 10, &["ok.txt"]);
        assert!(
            run_offline(req).await.is_err(),
            "accepted {namespace} directory symlink"
        );
        assert_eq!(std::fs::read_dir(&outside).unwrap().count(), 0);
    }
}

#[cfg(unix)]
#[tokio::test(flavor = "multi_thread")]
async fn content_permissions_follow_umask_without_exposing_private_state() {
    use std::os::unix::fs::PermissionsExt;
    let dir = tempfile::tempdir().unwrap();
    let content = b"normal content permissions".to_vec();
    let (id, wire) = make_wire_chunk(&content);
    let manifest = dir.path().join("permissions.manifest");
    std::fs::write(
        &manifest,
        serialize_manifest(&[
            TestFile {
                name: "empty.txt".into(),
                content: Vec::new(),
                chunks: Vec::new(),
            },
            TestFile {
                name: "data.bin".into(),
                chunks: vec![(
                    id,
                    SteamAdler32::compute(&content).0,
                    content.len() as u32,
                    0,
                )],
                content,
            },
        ]),
    )
    .unwrap();
    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .respond_with(ResponseTemplate::new(200).set_body_bytes(wire))
        .mount(&server)
        .await;
    for (mask, expected) in [("0022", 0o644), ("0002", 0o664), ("0077", 0o600)] {
        let out = dir.path().join(mask);
        let result = std::process::Command::new("sh")
            .args([
                "-c",
                "umask \"$1\"; shift; exec \"$@\"",
                "omega-permissions-test",
                mask,
            ])
            .arg(env!("CARGO_BIN_EXE_omega_factor"))
            .args([
                "-app",
                "480",
                "-depot",
                &DEPOT_ID.to_string(),
                "-manifest",
                &MANIFEST_GID.to_string(),
                "-depotkey",
                &hex(&KEY),
                "-manifestfile",
            ])
            .arg(&manifest)
            .arg("-dir")
            .arg(&out)
            .args(["-cdn-server", &format!("http://{}", server.address())])
            .output()
            .unwrap();
        assert!(
            result.status.success(),
            "{}",
            String::from_utf8_lossy(&result.stderr)
        );
        for name in ["empty.txt", "data.bin"] {
            assert_eq!(
                std::fs::metadata(out.join(name))
                    .unwrap()
                    .permissions()
                    .mode()
                    & 0o777,
                expected,
                "{name}, umask {mask}"
            );
        }
        for name in [
            ".omega/job.json",
            ".omega/journal.log",
            ".omega/install.lock",
            ".DepotDownloader/depot.json",
        ] {
            assert_eq!(
                std::fs::metadata(out.join(name))
                    .unwrap()
                    .permissions()
                    .mode()
                    & 0o777,
                0o600,
                "private {name}, umask {mask}"
            );
        }
    }
}

#[cfg(unix)]
#[tokio::test(flavor = "multi_thread")]
async fn empty_file_replacement_preserves_external_hardlink() {
    let dir = tempfile::tempdir().unwrap();
    let out = dir.path().join("install");
    std::fs::create_dir_all(&out).unwrap();
    let outside = dir.path().join("precious.txt");
    std::fs::write(&outside, b"keep me").unwrap();
    std::fs::hard_link(&outside, out.join("empty.txt")).unwrap();
    let manifest_path = dir.path().join("empty.manifest");
    std::fs::write(
        &manifest_path,
        serialize_manifest(&[TestFile {
            name: "empty.txt".into(),
            content: Vec::new(),
            chunks: Vec::new(),
        }]),
    )
    .unwrap();
    let mut req = JobRequest::new(480, out.clone());
    req.depots = vec![DepotSpec {
        depot_id: DEPOT_ID,
        manifest_id: MANIFEST_GID,
        manifest_path,
        key_hex: hex(&KEY),
    }];
    let (tx, drain) = drain_events();
    let report = omega_factor::run_job(req, Control::new(2), tx)
        .await
        .unwrap();
    drain.await.unwrap();
    assert!(report.success());
    assert_eq!(std::fs::read(out.join("empty.txt")).unwrap(), b"");
    assert_eq!(std::fs::read(&outside).unwrap(), b"keep me");
}

#[cfg(unix)]
#[tokio::test(flavor = "multi_thread")]
async fn symlinked_external_parent_is_rejected_without_escape() {
    let dir = tempfile::tempdir().unwrap();
    let out_dir = dir.path().join("install");
    let outside = dir.path().join("outside");
    std::fs::create_dir_all(&out_dir).unwrap();
    std::fs::create_dir_all(&outside).unwrap();
    std::os::unix::fs::symlink(&outside, out_dir.join("assets")).unwrap();

    // Manifest with an empty file inside `assets/probe.txt` — pre-existing
    // external directory symlink must be rejected before creating anything outside.
    let manifest_bytes = serialize_manifest(&[TestFile {
        name: "assets/probe.txt".into(),
        content: Vec::new(),
        chunks: Vec::new(),
    }]);
    let manifest_path = dir.path().join("escape.manifest");
    std::fs::write(&manifest_path, &manifest_bytes).unwrap();

    let server = MockServer::start().await;
    let mut req = JobRequest::new(480, out_dir.clone());
    req.depots = vec![DepotSpec {
        depot_id: DEPOT_ID,
        manifest_id: MANIFEST_GID,
        manifest_path,
        key_hex: hex(&KEY),
    }];
    req.servers = ServerSource::Explicit(vec![Server::parse_explicit(&format!(
        "http://{}",
        server.address()
    ))
    .unwrap()]);

    let (tx, drain) = drain_events();
    let report = omega_factor::run_job(req, Control::new(2), tx)
        .await
        .unwrap();
    let _ = drain.await.unwrap();
    assert!(
        !report.success(),
        "escaping symlinked parent must fail depot"
    );
    assert!(!outside.join("probe.txt").exists());
}

#[cfg(unix)]
#[tokio::test(flavor = "multi_thread")]
async fn intra_depot_symlink_parent_is_allowed() {
    let payload = pattern(77, 4_096);
    let (cid, wire) = make_wire_chunk(&payload);
    let manifest_bytes = serialize_manifest(&[TestFile {
        name: "lib/mod.bin".into(),
        content: payload.clone(),
        chunks: vec![(
            cid,
            SteamAdler32::compute(&payload).0,
            payload.len() as u32,
            0,
        )],
    }]);

    let dir = tempfile::tempdir().unwrap();
    let out_dir = dir.path().join("install");
    std::fs::create_dir_all(out_dir.join("lib64")).unwrap();
    std::os::unix::fs::symlink("lib64", out_dir.join("lib")).unwrap();
    let manifest_path = dir.path().join("intra.manifest");
    std::fs::write(&manifest_path, &manifest_bytes).unwrap();

    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .and(path(format!("/depot/{DEPOT_ID}/chunk/{cid}")))
        .respond_with(ResponseTemplate::new(200).set_body_bytes(wire))
        .mount(&server)
        .await;

    let mut req = JobRequest::new(480, out_dir.clone());
    req.depots = vec![DepotSpec {
        depot_id: DEPOT_ID,
        manifest_id: MANIFEST_GID,
        manifest_path,
        key_hex: hex(&KEY),
    }];
    req.servers = ServerSource::Explicit(vec![Server::parse_explicit(&format!(
        "http://{}",
        server.address()
    ))
    .unwrap()]);

    let (tx, drain) = drain_events();
    let report = omega_factor::run_job(req, Control::new(2), tx)
        .await
        .unwrap();
    let _ = drain.await.unwrap();
    assert!(report.success(), "intra-depot dir link failed: {report:?}");
    assert_eq!(
        std::fs::read(out_dir.join("lib64/mod.bin")).unwrap(),
        payload
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn concurrent_depots_overlapping_path_resolves_deterministically() {
    let old_content = pattern(81, 8_192);
    let new_content = pattern(82, 12_288);
    let (cid_old, wire_old) = make_wire_chunk(&old_content);
    let (cid_new, wire_new) = make_wire_chunk(&new_content);

    // Both depots declare `shared/config.bin` with DIFFERENT contents; depot 732
    // is listed second and must deterministically own it without racing.
    let m1 = serialize_manifest_for(
        &[TestFile {
            name: "shared/config.bin".into(),
            content: old_content.clone(),
            chunks: vec![(
                cid_old,
                SteamAdler32::compute(&old_content).0,
                old_content.len() as u32,
                0,
            )],
        }],
        731,
        10,
    );
    let m2 = serialize_manifest_for(
        &[TestFile {
            name: "./shared/config.bin".into(),
            content: new_content.clone(),
            chunks: vec![(
                cid_new,
                SteamAdler32::compute(&new_content).0,
                new_content.len() as u32,
                0,
            )],
        }],
        732,
        20,
    );

    let dir = tempfile::tempdir().unwrap();
    let out_dir = dir.path().join("install");
    let mp1 = dir.path().join("731.manifest");
    let mp2 = dir.path().join("732.manifest");
    std::fs::write(&mp1, &m1).unwrap();
    std::fs::write(&mp2, &m2).unwrap();

    let server = MockServer::start().await;
    // Only depot 732's chunk should ever be requested!
    Mock::given(method("GET"))
        .and(path(format!("/depot/732/chunk/{cid_new}")))
        .respond_with(ResponseTemplate::new(200).set_body_bytes(wire_new))
        .mount(&server)
        .await;
    Mock::given(method("GET"))
        .and(path(format!("/depot/731/chunk/{cid_old}")))
        .respond_with(ResponseTemplate::new(200).set_body_bytes(wire_old))
        .expect(0)
        .mount(&server)
        .await;

    let mut req = JobRequest::new(480, out_dir.clone());
    req.depots = vec![
        DepotSpec {
            depot_id: 731,
            manifest_id: 10,
            manifest_path: mp1.clone(),
            key_hex: hex(&KEY),
        },
        DepotSpec {
            depot_id: 732,
            manifest_id: 20,
            manifest_path: mp2.clone(),
            key_hex: hex(&KEY),
        },
    ];
    req.servers = ServerSource::Explicit(vec![Server::parse_explicit(&format!(
        "http://{}",
        server.address()
    ))
    .unwrap()]);

    let (tx, drain) = drain_events();
    let report = omega_factor::run_job(req.clone(), Control::new(4), tx)
        .await
        .unwrap();
    let _ = drain.await.unwrap();
    assert!(report.success(), "overlapping-path job failed: {report:?}");
    assert_eq!(
        std::fs::read(out_dir.join("shared/config.bin")).unwrap(),
        new_content
    );

    // Subsequent -validate verification across both depots must still pass with 0 wire bytes.
    req.verify = true;
    let (vtx, vdrain) = drain_events();
    let vreport = omega_factor::run_job(req, Control::new(4), vtx)
        .await
        .unwrap();
    let _ = vdrain.await.unwrap();
    assert!(vreport.success());
    assert_eq!(vreport.wire_bytes, 0);
}

#[tokio::test(flavor = "multi_thread")]
async fn persistence_failure_fails_depot_instead_of_reporting_success() {
    let payload = pattern(91, 4_096);
    let (cid, wire) = make_wire_chunk(&payload);
    let manifest_bytes = serialize_manifest(&[TestFile {
        name: "app.bin".into(),
        content: payload.clone(),
        chunks: vec![(
            cid,
            SteamAdler32::compute(&payload).0,
            payload.len() as u32,
            0,
        )],
    }]);

    let dir = tempfile::tempdir().unwrap();
    let out_dir = dir.path().join("install");
    // Pre-create `.DepotDownloader/depot.json` as a directory so DepotConfig::save
    // rename fails deterministically even on privileged UIDs.
    std::fs::create_dir_all(out_dir.join(".DepotDownloader/depot.json")).unwrap();
    let manifest_path = dir.path().join("persist.manifest");
    std::fs::write(&manifest_path, &manifest_bytes).unwrap();

    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .and(path(format!("/depot/{DEPOT_ID}/chunk/{cid}")))
        .respond_with(ResponseTemplate::new(200).set_body_bytes(wire))
        .mount(&server)
        .await;

    let mut req = JobRequest::new(480, out_dir.clone());
    req.depots = vec![DepotSpec {
        depot_id: DEPOT_ID,
        manifest_id: MANIFEST_GID,
        manifest_path,
        key_hex: hex(&KEY),
    }];
    req.servers = ServerSource::Explicit(vec![Server::parse_explicit(&format!(
        "http://{}",
        server.address()
    ))
    .unwrap()]);

    let (tx, drain) = drain_events();
    let report = omega_factor::run_job(req, Control::new(2), tx)
        .await
        .unwrap();
    let _ = drain.await.unwrap();
    assert!(
        !report.success(),
        "depot must fail when DepotConfig::save cannot persist"
    );
    let spec = omega_factor::load_job_spec(&out_dir).unwrap();
    assert_eq!(spec.status, "failed");
}

// ---------------------------------------------------------------------------
// Priority-1 worker integrity regressions (PARITY_AUDIT findings 4-6):
// actual CLI `resume -validate`, non-atomic same-inode reorder safety, and
// terminal bookkeeping failures after durable per-depot completion.
// ---------------------------------------------------------------------------

fn tamper_same_size_same_mtime(path: &std::path::Path, expected: &[u8]) -> Vec<u8> {
    let orig_mtime = std::fs::metadata(path).unwrap().modified().unwrap();
    let mut tampered = expected.to_vec();
    tampered[0] ^= 0xFF;
    {
        let f = std::fs::OpenOptions::new().write(true).open(path).unwrap();
        use std::io::Write;
        (&f).write_all(&tampered).unwrap();
        f.set_modified(orig_mtime).unwrap();
    }
    tampered
}

fn run_cli_resume(out: &std::path::Path, extra: &[&str]) -> std::process::Output {
    let mut args: Vec<String> = vec![
        "resume".into(),
        "-dir".into(),
        out.to_str().unwrap().to_owned(),
        "-depotkey".into(),
        hex(&KEY),
    ];
    args.extend(extra.iter().map(|s| s.to_string()));
    std::process::Command::new(env!("CARGO_BIN_EXE_omega_factor"))
        .args(&args)
        .output()
        .unwrap()
}

#[tokio::test(flavor = "multi_thread")]
async fn priority1_cli_resume_validate_repairs_tamper_and_preserves_saved_default() {
    let (manifest_bytes, wires, expected) = build_fixture();
    let server = MockServer::start().await;
    mount_chunks(&server, &wires).await;

    let dir = tempfile::tempdir().unwrap();
    let manifest_path = dir
        .path()
        .join(format!("{DEPOT_ID}_{MANIFEST_GID}.manifest"));
    std::fs::write(&manifest_path, &manifest_bytes).unwrap();
    let out_dir = dir.path().join("out");

    let mut req = JobRequest::new(480, out_dir.clone());
    req.depots = vec![DepotSpec {
        depot_id: DEPOT_ID,
        manifest_id: MANIFEST_GID,
        manifest_path: manifest_path.clone(),
        key_hex: hex(&KEY),
    }];
    req.servers = ServerSource::Explicit(vec![Server::parse_explicit(&format!(
        "http://{}",
        server.address()
    ))
    .unwrap()]);
    assert!(run_offline(req).await.unwrap().success());
    assert!(
        !omega_factor::load_job_spec(&out_dir)
            .unwrap()
            .request
            .verify
    );

    let target = out_dir.join("data.bin");
    // Baseline: plain CLI resume preserves saved verify=false, so the
    // same-size/same-mtime tamper is skipped untouched.
    let tampered = tamper_same_size_same_mtime(&target, &expected[1].1);
    let plain = run_cli_resume(&out_dir, &[]);
    assert!(
        plain.status.success(),
        "plain resume failed: {}",
        String::from_utf8_lossy(&plain.stderr)
    );
    assert_eq!(std::fs::read(&target).unwrap(), tampered);

    // Actual CLI resume -validate must apply the override to the saved
    // request and repair the tamper.
    let validated = run_cli_resume(&out_dir, &["-validate"]);
    assert!(
        validated.status.success(),
        "resume -validate failed: {}",
        String::from_utf8_lossy(&validated.stderr)
    );
    assert_eq!(
        std::fs::read(&target).unwrap(),
        expected[1].1,
        "resume -validate must repair same-size/same-mtime corruption"
    );
    assert!(
        omega_factor::load_job_spec(&out_dir)
            .unwrap()
            .request
            .verify,
        "validated resume must persist verify=true as the saved default"
    );

    // Saved default preserved: a later plain resume still validates.
    let _tampered2 = tamper_same_size_same_mtime(&target, &expected[1].1);
    let again = run_cli_resume(&out_dir, &[]);
    assert!(
        again.status.success(),
        "plain resume after -validate failed: {}",
        String::from_utf8_lossy(&again.stderr)
    );
    assert_eq!(std::fs::read(&target).unwrap(), expected[1].1);
}

#[tokio::test(flavor = "multi_thread")]
async fn priority1_cli_resume_rejects_unsupported_flags_without_touching_install() {
    let (manifest_bytes, wires, expected) = build_fixture();
    let server = MockServer::start().await;
    mount_chunks(&server, &wires).await;

    let dir = tempfile::tempdir().unwrap();
    let manifest_path = dir
        .path()
        .join(format!("{DEPOT_ID}_{MANIFEST_GID}.manifest"));
    std::fs::write(&manifest_path, &manifest_bytes).unwrap();
    let out_dir = dir.path().join("out");

    let mut req = JobRequest::new(480, out_dir.clone());
    req.depots = vec![DepotSpec {
        depot_id: DEPOT_ID,
        manifest_id: MANIFEST_GID,
        manifest_path: manifest_path.clone(),
        key_hex: hex(&KEY),
    }];
    req.servers = ServerSource::Explicit(vec![Server::parse_explicit(&format!(
        "http://{}",
        server.address()
    ))
    .unwrap()]);
    assert!(run_offline(req).await.unwrap().success());

    let target = out_dir.join("data.bin");
    let tampered = tamper_same_size_same_mtime(&target, &expected[1].1);
    let spec_before = std::fs::read(out_dir.join(".omega/job.json")).unwrap();
    for extra in [
        &["-app", "480"][..],
        &["-filelist", "/nonexistent-selection.txt"][..],
        &["-max-downloads", "2"][..],
        &["-cellid", "3"][..],
        &["-non-atomic"][..],
    ] {
        let out = run_cli_resume(&out_dir, extra);
        assert!(
            !out.status.success(),
            "unsupported resume flag {extra:?} must be rejected, not ignored"
        );
        let stderr = String::from_utf8_lossy(&out.stderr);
        assert!(
            stderr.contains("unsupported"),
            "stderr for {extra:?} must name the rejection as unsupported: {stderr}"
        );
        assert_eq!(
            std::fs::read(&target).unwrap(),
            tampered,
            "rejected resume {extra:?} must not touch installed bytes"
        );
        assert_eq!(
            std::fs::read(out_dir.join(".omega/job.json")).unwrap(),
            spec_before,
            "rejected resume {extra:?} must not rewrite the saved spec"
        );
    }

    // Proxy guard still enforced even when -validate (a supported flag)
    // is supplied: no proxy and no explicit direct consent -> denied.
    let dir2 = tempfile::tempdir().unwrap();
    let out2 = dir2.path().join("install");
    let mut proxied = empty_request(dir2.path(), &out2, 731, 10, &["ok.txt"]);
    proxied.proxy = Some("socks5h://127.0.0.1:9".into());
    assert!(run_offline(proxied).await.unwrap().success());
    let before = std::fs::read(out2.join(".omega/job.json")).unwrap();
    let denied = run_cli_resume(&out2, &["-validate"]);
    assert!(
        !denied.status.success(),
        "resume -validate must not bypass the proxy guard"
    );
    assert!(
        String::from_utf8_lossy(&denied.stderr).contains("proxy"),
        "denial must mention the proxy requirement: {}",
        String::from_utf8_lossy(&denied.stderr)
    );
    assert_eq!(std::fs::read(out2.join(".omega/job.json")).unwrap(), before);

    // Attached boolean values are rejected at parse time: `--allow-direct-
    // resume=false` must NOT be treated as the bare consent flag (and must
    // fail without launching the job at all).
    for consent in ["--allow-direct-resume=false", "-allow-direct-resume=false"] {
        let out = run_cli_resume(&out2, &[consent]);
        assert!(
            !out.status.success(),
            "{consent} must be rejected, not treated as consent"
        );
        let stderr = String::from_utf8_lossy(&out.stderr);
        assert!(
            stderr.contains("does not take a value"),
            "stderr for {consent} must reject the attached value: {stderr}"
        );
        assert_eq!(
            std::fs::read(out2.join(".omega/job.json")).unwrap(),
            before,
            "{consent} must fail before launching the job (spec untouched)"
        );
        assert_eq!(std::fs::read(out2.join("ok.txt")).unwrap(), b"");
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn priority1_cli_resume_manifest_only_rejected_both_spellings_and_list_still_works() {
    // A saved (running) spec exists, and the invocation carries inputs that
    // are fully valid for `list` — so on the buggy parser, where
    // `-manifest-only` overwrote the explicit `resume` subcommand, this
    // would have run as `list` and succeeded. The explicit subcommand must
    // stay authoritative and the flag must be rejected as unsupported.
    let dir = tempfile::tempdir().unwrap();
    let out = dir.path().join("install");
    let req = empty_request(dir.path(), &out, DEPOT_ID, MANIFEST_GID, &["hello.txt"]);
    omega_factor::save_job_spec(&out, &req, "running", Some("job-list".into())).unwrap();
    let spec_before = std::fs::read(out.join(".omega/job.json")).unwrap();
    let manifest_path = dir
        .path()
        .join(format!("{DEPOT_ID}_{MANIFEST_GID}.manifest"));
    let depot_s = DEPOT_ID.to_string();
    let gid_s = MANIFEST_GID.to_string();
    let list_out_file = out.join(format!("manifest_{DEPOT_ID}_{MANIFEST_GID}.txt"));

    for flag in ["-manifest-only", "-manifest_only"] {
        let denied = run_cli_resume(
            &out,
            &[
                "-app",
                "480",
                "-depot",
                &depot_s,
                "-manifest",
                &gid_s,
                "-manifestfile",
                manifest_path.to_str().unwrap(),
                flag,
            ],
        );
        assert!(
            !denied.status.success(),
            "resume {flag} must be rejected, not switched to list"
        );
        let stderr = String::from_utf8_lossy(&denied.stderr);
        assert!(
            stderr.contains("unsupported") && stderr.contains(flag),
            "stderr for resume {flag} must name it as unsupported: {stderr}"
        );
        assert!(
            !list_out_file.exists(),
            "resume {flag} must not run list (no manifest txt written)"
        );
        assert_eq!(
            std::fs::read(out.join(".omega/job.json")).unwrap(),
            spec_before,
            "resume {flag} must not touch the saved spec"
        );
    }

    // Positive control: without an explicit subcommand, both spellings
    // still mean `list` and succeed with valid inputs.
    for flag in ["-manifest-only", "-manifest_only"] {
        let listed = std::process::Command::new(env!("CARGO_BIN_EXE_omega_factor"))
            .args([
                flag,
                "-app",
                "480",
                "-depot",
                &depot_s,
                "-manifest",
                &gid_s,
                "-manifestfile",
                manifest_path.to_str().unwrap(),
                "-depotkey",
                &hex(&KEY),
                "-dir",
                out.to_str().unwrap(),
                "--json",
            ])
            .output()
            .unwrap();
        assert!(
            listed.status.success(),
            "bare {flag} must still list: {}",
            String::from_utf8_lossy(&listed.stderr)
        );
        assert!(
            String::from_utf8_lossy(&listed.stdout).contains("hello.txt"),
            "bare {flag} must list hello.txt: {}",
            String::from_utf8_lossy(&listed.stdout)
        );
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn explicit_download_manifest_only_lists_without_downloading() {
    // Explicit `download -manifest-only` must preserve the legacy listing
    // behavior; it must never silently execute a download instead.
    let dir = tempfile::tempdir().unwrap();
    let out = dir.path().join("install");
    let manifest_path = dir
        .path()
        .join(format!("{DEPOT_ID}_{MANIFEST_GID}.manifest"));
    let _req = empty_request(dir.path(), &out, DEPOT_ID, MANIFEST_GID, &["hello.txt"]);
    let depot_s = DEPOT_ID.to_string();
    let gid_s = MANIFEST_GID.to_string();
    for flag in ["-manifest-only", "-manifest_only"] {
        let listed = std::process::Command::new(env!("CARGO_BIN_EXE_omega_factor"))
            .args([
                "download",
                flag,
                "-app",
                "480",
                "-depot",
                &depot_s,
                "-manifest",
                &gid_s,
                "-manifestfile",
                manifest_path.to_str().unwrap(),
                "-depotkey",
                &hex(&KEY),
                "-dir",
                out.to_str().unwrap(),
                "--json",
            ])
            .output()
            .unwrap();
        assert!(
            listed.status.success(),
            "explicit download {flag} must list: {}",
            String::from_utf8_lossy(&listed.stderr)
        );
        assert!(
            String::from_utf8_lossy(&listed.stdout).contains("hello.txt"),
            "explicit download {flag} must list hello.txt: {}",
            String::from_utf8_lossy(&listed.stdout)
        );
        assert!(
            !out.join(".omega/job.json").exists(),
            "explicit download {flag} must not start a download job"
        );
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn cli_resume_manifest_overrides_and_ack_rejection() {
    // Deleted saved (temp) manifest paths are supplied read-only via
    // --resume-manifest; wrong-GID/duplicate/unknown overrides and
    // missing inputs refuse before any content work, and an already
    // acknowledged attempt is refused by the lease check in run_job.
    let dir = tempfile::tempdir().unwrap();
    let out = dir.path().join("install");
    let mut req = empty_request(dir.path(), &out, DEPOT_ID, MANIFEST_GID, &["hello.txt"]);
    let saved_bytes = std::fs::read(&req.depots[0].manifest_path).unwrap();
    let gone_path = dir.path().join("gone.manifest");
    req.depots[0].manifest_path = gone_path.clone();
    omega_factor::save_job_spec(&out, &req, "running", Some("job-ovr".into())).unwrap();
    let spec_before = std::fs::read(out.join(".omega/job.json")).unwrap();
    let durable = dir.path().join("durable.manifest");
    std::fs::write(&durable, &saved_bytes).unwrap();
    let ovr = format!("{DEPOT_ID}={}", durable.display());

    // Missing input, no override: refuse before touching the install.
    let denied = run_cli_resume(&out, &["-cdn-server", "http://127.0.0.1:9"]);
    assert!(
        !denied.status.success(),
        "missing saved manifest must refuse"
    );
    assert!(
        String::from_utf8_lossy(&denied.stderr).contains("unavailable"),
        "stderr: {}",
        String::from_utf8_lossy(&denied.stderr)
    );
    assert_eq!(
        std::fs::read(out.join(".omega/job.json")).unwrap(),
        spec_before
    );

    // Wrong-GID override file: identity mismatch refuses.
    let wrong = dir.path().join("wrong.manifest");
    let wrong_files = vec![TestFile {
        name: "hello.txt".into(),
        content: Vec::new(),
        chunks: Vec::new(),
    }];
    std::fs::write(&wrong, serialize_manifest_for(&wrong_files, DEPOT_ID, 111)).unwrap();
    let denied = run_cli_resume(
        &out,
        &[
            "--resume-manifest",
            &format!("{DEPOT_ID}={}", wrong.display()),
            "-cdn-server",
            "http://127.0.0.1:9",
        ],
    );
    assert!(!denied.status.success(), "wrong-GID override must refuse");
    assert!(
        String::from_utf8_lossy(&denied.stderr).contains("identity does not match"),
        "stderr: {}",
        String::from_utf8_lossy(&denied.stderr)
    );
    assert_eq!(
        std::fs::read(out.join(".omega/job.json")).unwrap(),
        spec_before
    );

    // Duplicate and unknown-depot overrides refuse.
    let denied = run_cli_resume(
        &out,
        &["--resume-manifest", &ovr, "--resume-manifest", &ovr],
    );
    assert!(!denied.status.success());
    assert!(String::from_utf8_lossy(&denied.stderr).contains("duplicate"));
    let denied = run_cli_resume(&out, &["--resume-manifest", "999999=/tmp/x.manifest"]);
    assert!(!denied.status.success());
    assert!(String::from_utf8_lossy(&denied.stderr).contains("not in the saved job"));
    assert_eq!(
        std::fs::read(out.join(".omega/job.json")).unwrap(),
        spec_before
    );

    // Exact durable override resumes and completes (empty file: no network).
    let ok = run_cli_resume(
        &out,
        &[
            "--resume-manifest",
            &ovr,
            "-cdn-server",
            "http://127.0.0.1:9",
        ],
    );
    assert!(
        ok.status.success(),
        "override resume must succeed: {}",
        String::from_utf8_lossy(&ok.stderr)
    );
    let spec: serde_json::Value =
        serde_json::from_slice(&std::fs::read(out.join(".omega/job.json")).unwrap()).unwrap();
    assert_eq!(spec["status"], "completed");
    let bound_job = spec["job_id"].as_str().unwrap().to_owned();

    // Legacy ack (job-only) on disk: the lease check refuses a rerun.
    std::fs::write(
        out.join(".omega/finalization-done.json"),
        format!("{{\"intent_id\":null,\"worker_job_id\":\"{bound_job}\"}}"),
    )
    .unwrap();
    let spec_acked = std::fs::read(out.join(".omega/job.json")).unwrap();
    let denied = run_cli_resume(
        &out,
        &[
            "--resume-manifest",
            &ovr,
            "-cdn-server",
            "http://127.0.0.1:9",
        ],
    );
    assert!(!denied.status.success(), "acked attempt must refuse");
    assert!(
        String::from_utf8_lossy(&denied.stderr).contains("already finalized"),
        "stderr: {}",
        String::from_utf8_lossy(&denied.stderr)
    );
    assert_eq!(
        std::fs::read(out.join(".omega/job.json")).unwrap(),
        spec_acked
    );
}

fn run_worker_args(args: &[String]) -> std::process::Output {
    std::process::Command::new(env!("CARGO_BIN_EXE_omega_factor"))
        .args(args)
        .output()
        .unwrap()
}

fn ack_regression_intent(intent_id: &str, gid: u64) -> omega_factor::jobspec::InstallIntent {
    omega_factor::jobspec::InstallIntent {
        intent_id: intent_id.to_owned(),
        worker_job_id: None,
        schema_version: omega_factor::jobspec::INSTALL_INTENT_SCHEMA,
        appid: "480".into(),
        game_name: "Sample".into(),
        installdir: String::new(),
        desired_depot_ids: vec![DEPOT_ID.to_string()],
        manifests: std::collections::HashMap::from([(DEPOT_ID.to_string(), gid.to_string())]),
        buildid: "1".into(),
        branch: "public".into(),
        pin_build: None,
        is_rollback: false,
        is_bundle_stale: false,
        is_dlc_only: false,
        selected_dlcs: Vec::new(),
        selected_files: Vec::new(),
        proxy_required: false,
        is_standalone: false,
    }
}

/// Plain fresh-download CLI args (no `resume`, no `-intent` unless the
/// caller appends one): the public-CLI shape a user runs after an acked
/// install to verify or update in place.
fn plain_download_args(
    out: &std::path::Path,
    gid: u64,
    manifest_path: &std::path::Path,
    validate: bool,
) -> Vec<String> {
    let mut args = vec![
        "-app".into(),
        "480".into(),
        "-depot".into(),
        DEPOT_ID.to_string(),
        "-manifest".into(),
        gid.to_string(),
        "-manifestfile".into(),
        manifest_path.to_str().unwrap().into(),
        "-depotkey".into(),
        hex(&KEY),
        "-dir".into(),
        out.to_str().unwrap().into(),
    ];
    if validate {
        args.push("-validate".into());
    }
    args.push("-cdn-server".into());
    args.push("http://127.0.0.1:9".into());
    args
}

#[tokio::test(flavor = "multi_thread")]
async fn fresh_verify_and_update_supersede_finalization_ack() {
    // Reviewer regression: a completed+acknowledged attempt must refuse an
    // exact *resume*, but a FRESH download/verify/update on the same output
    // dir must supersede the prior ack (new running spec drops the stale
    // ack) instead of failing with "attempt already finalized" — including
    // a PLAIN CLI download with a changed GID and NO staged `-intent`,
    // which must not inherit the completed attempt's saved intent (its
    // manifest map pins the old GID and would reject the update).
    let dir = tempfile::tempdir().unwrap();
    let out = dir.path().join("install");
    let mut req = empty_request(dir.path(), &out, DEPOT_ID, MANIFEST_GID, &["hello.txt"]);
    req.install_intent = Some(ack_regression_intent("intent-ack-1", MANIFEST_GID));
    assert!(run_offline(req).await.unwrap().success());
    let bound_job = omega_factor::load_job_spec(&out)
        .unwrap()
        .job_id
        .expect("completed job bound");
    let ack_path = out.join(".omega/finalization-done.json");
    let loose_intent_path = out.join(".omega/install-intent.json");
    let acked = run_worker_args(&[
        "ack-finalized".into(),
        "-dir".into(),
        out.to_str().unwrap().into(),
        "-intent".into(),
        "intent-ack-1".into(),
        "-job".into(),
        bound_job.clone(),
    ]);
    assert!(
        acked.status.success(),
        "ack-finalized must succeed: {}",
        String::from_utf8_lossy(&acked.stderr)
    );
    assert!(ack_path.exists(), "ack must be durable");

    // Exact resume of the acked attempt still refuses, untouched.
    let denied = run_cli_resume(&out, &[]);
    assert!(
        !denied.status.success(),
        "exact resume of acked attempt must refuse"
    );
    assert!(
        String::from_utf8_lossy(&denied.stderr).contains("already finalized"),
        "stderr: {}",
        String::from_utf8_lossy(&denied.stderr)
    );
    assert!(ack_path.exists(), "refused resume must not drop the ack");
    assert!(
        loose_intent_path.exists(),
        "setup: acked intent-bound install must carry the loose intent sidecar"
    );

    // Plain SAME-GID fresh verify (public CLI, NO staged intent) after the
    // ack — the reviewer repro: the new no-intent spec must retire the
    // obsolete loose intent sidecar owned by the superseded attempt, so
    // the old intent can never be attributed to the new job (its scope
    // matches this same-GID spec, unlike a changed-GID update).
    let same_gid_manifest = dir
        .path()
        .join(format!("{DEPOT_ID}_{MANIFEST_GID}.manifest"));
    let plain_same_gid_verify = run_worker_args(&plain_download_args(
        &out,
        MANIFEST_GID,
        &same_gid_manifest,
        true,
    ));
    assert!(
        plain_same_gid_verify.status.success(),
        "plain same-GID fresh verify after ack must succeed: {}",
        String::from_utf8_lossy(&plain_same_gid_verify.stderr)
    );
    let spec_same_gid = omega_factor::load_job_spec(&out).unwrap();
    assert_eq!(spec_same_gid.status, "completed");
    assert_eq!(
        spec_same_gid.request.depots[0].manifest_id, MANIFEST_GID,
        "same-GID verify keeps the GID"
    );
    assert!(
        spec_same_gid.install_intent.is_none(),
        "plain same-GID verify must not inherit the acked intent"
    );
    assert_ne!(
        spec_same_gid.job_id.as_deref(),
        Some(bound_job.as_str()),
        "plain same-GID verify is a new attempt"
    );
    assert!(
        !ack_path.exists(),
        "plain same-GID verify drops the prior ack"
    );
    assert!(
        !loose_intent_path.exists(),
        "fresh no-intent supersede must retire the obsolete loose install-intent sidecar"
    );

    // Plain fresh update (public CLI, NO staged intent) to a changed GID
    // after the ack: must succeed and must NOT inherit the completed
    // attempt's intent (which pins the old GID in its manifest map).
    let gid_v2 = MANIFEST_GID + 1;
    let req_v2 = empty_request(dir.path(), &out, DEPOT_ID, gid_v2, &["hello2.txt"]);
    let manifest_v2 = req_v2.depots[0].manifest_path.clone();
    let plain_update = run_worker_args(&plain_download_args(&out, gid_v2, &manifest_v2, false));
    assert!(
        plain_update.status.success(),
        "plain fresh update (changed GID, no -intent) after ack must succeed: {}",
        String::from_utf8_lossy(&plain_update.stderr)
    );
    assert!(out.join("hello2.txt").exists(), "updated file must land");
    let spec_update = omega_factor::load_job_spec(&out).unwrap();
    assert_eq!(spec_update.status, "completed");
    assert_eq!(spec_update.request.depots[0].manifest_id, gid_v2);
    assert!(
        spec_update.install_intent.is_none(),
        "fresh superseding a completed attempt must not inherit its intent: {:?}",
        spec_update.install_intent
    );
    assert!(
        !ack_path.exists(),
        "plain fresh update must supersede (drop) the prior attempt's ack"
    );
    assert!(
        !loose_intent_path.exists(),
        "plain fresh update keeps the retired loose intent sidecar gone"
    );

    // Plain fresh verify (no -intent) on the updated install.
    let fresh_verify = run_worker_args(&plain_download_args(&out, gid_v2, &manifest_v2, true));
    assert!(
        fresh_verify.status.success(),
        "plain fresh verify after ack must succeed: {}",
        String::from_utf8_lossy(&fresh_verify.stderr)
    );
    let spec_verify = omega_factor::load_job_spec(&out).unwrap();
    assert_eq!(spec_verify.status, "completed");
    assert_eq!(spec_verify.request.depots[0].manifest_id, gid_v2);
    assert!(
        spec_verify.install_intent.is_none(),
        "plain fresh verify must not inherit a completed attempt's intent"
    );
    assert!(
        !loose_intent_path.exists(),
        "plain fresh verify keeps the retired loose intent sidecar gone"
    );

    // A staged-intent fresh update binds a new intent that can be acked,
    // then a plain (no -intent) fresh update to yet another GID after
    // that ack must again succeed without inheriting the acked intent.
    let gid_v3 = MANIFEST_GID + 2;
    let req_v3 = empty_request(dir.path(), &out, DEPOT_ID, gid_v3, &["hello3.txt"]);
    let manifest_v3 = req_v3.depots[0].manifest_path.clone();
    let intent2_path = dir.path().join("intent-ack-2.json");
    std::fs::write(
        &intent2_path,
        serde_json::to_string(&ack_regression_intent("intent-ack-2", gid_v3)).unwrap(),
    )
    .unwrap();
    let mut staged_args = plain_download_args(&out, gid_v3, &manifest_v3, false);
    staged_args.push("-intent".into());
    staged_args.push(intent2_path.to_str().unwrap().into());
    let staged_update = run_worker_args(&staged_args);
    assert!(
        staged_update.status.success(),
        "staged fresh update must succeed: {}",
        String::from_utf8_lossy(&staged_update.stderr)
    );
    let staged_job = omega_factor::load_job_spec(&out)
        .unwrap()
        .job_id
        .expect("staged update job bound");
    // The staged attempt's loose sidecar is current-owned: it must exist
    // and bind exactly its (intent, job) pair.
    let loose_staged: serde_json::Value =
        serde_json::from_slice(&std::fs::read(&loose_intent_path).unwrap()).unwrap();
    assert_eq!(loose_staged["intent_id"], "intent-ack-2");
    assert_eq!(loose_staged["worker_job_id"], staged_job.as_str());
    let acked2 = run_worker_args(&[
        "ack-finalized".into(),
        "-dir".into(),
        out.to_str().unwrap().into(),
        "-intent".into(),
        "intent-ack-2".into(),
        "-job".into(),
        staged_job,
    ]);
    assert!(
        acked2.status.success(),
        "ack of staged fresh update must succeed: {}",
        String::from_utf8_lossy(&acked2.stderr)
    );
    assert!(ack_path.exists());

    let gid_v4 = MANIFEST_GID + 3;
    let req_v4 = empty_request(dir.path(), &out, DEPOT_ID, gid_v4, &["hello4.txt"]);
    let manifest_v4 = req_v4.depots[0].manifest_path.clone();
    let plain_update2 = run_worker_args(&plain_download_args(&out, gid_v4, &manifest_v4, false));
    assert!(
        plain_update2.status.success(),
        "plain fresh update (changed GID, no -intent) after staged ack must succeed: {}",
        String::from_utf8_lossy(&plain_update2.stderr)
    );
    assert!(
        out.join("hello4.txt").exists(),
        "second updated file must land"
    );
    let spec_final = omega_factor::load_job_spec(&out).unwrap();
    assert_eq!(spec_final.status, "completed");
    assert_eq!(spec_final.request.depots[0].manifest_id, gid_v4);
    assert!(
        spec_final.install_intent.is_none(),
        "plain fresh update after ack must not inherit the acked intent"
    );
    assert!(
        !ack_path.exists(),
        "plain fresh update must supersede (drop) the staged attempt's ack"
    );
    assert!(
        !loose_intent_path.exists(),
        "plain fresh update after staged ack must retire its loose intent sidecar"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn existing_ack_idempotent_path_preserves_ack_and_engine_still_suppresses() {
    // The existing-ack branch of `ack_finalized` must return Ok only
    // after a successful pinned parent-dir fsync (its error propagation
    // is unit-proven in jobspec against a real failing fd; a directory
    // EIO cannot be injected into a tempdir in-process), must preserve
    // the valid ack byte-for-byte, and the engine's ack guard must
    // still suppress an exact resume once that sync succeeds.
    let dir = tempfile::tempdir().unwrap();
    let out = dir.path().join("install");
    let mut req = empty_request(dir.path(), &out, DEPOT_ID, MANIFEST_GID, &["hello.txt"]);
    req.install_intent = Some(ack_regression_intent("intent-ack-1", MANIFEST_GID));
    assert!(run_offline(req).await.unwrap().success());
    let bound_job = omega_factor::load_job_spec(&out)
        .unwrap()
        .job_id
        .expect("completed job bound");

    omega_factor::ack_finalized(&out, "intent-ack-1", &bound_job).unwrap();
    let ack_path = out.join(".omega/finalization-done.json");
    let ack_bytes = std::fs::read(&ack_path).unwrap();

    // Idempotent second ack: Ok (parent fsync succeeded), ack preserved.
    omega_factor::ack_finalized(&out, "intent-ack-1", &bound_job).unwrap();
    assert_eq!(
        std::fs::read(&ack_path).unwrap(),
        ack_bytes,
        "idempotent existing-ack Ok must preserve the valid ack untouched"
    );

    // Engine suppression still fires for an exact resume of the acked job.
    let mut resume = empty_request(dir.path(), &out, DEPOT_ID, MANIFEST_GID, &["hello.txt"]);
    resume.expected_job_id = Some(bound_job.clone());
    let err = run_offline(resume).await.unwrap_err();
    assert!(
        err.to_string().contains("already finalized"),
        "acked exact resume must still be suppressed after dir sync: {err}"
    );
    assert_eq!(
        std::fs::read(&ack_path).unwrap(),
        ack_bytes,
        "engine suppression must not modify the ack"
    );
}

#[cfg(unix)]
fn make_fifo(path: &std::path::Path) {
    assert!(
        std::process::Command::new("mkfifo")
            .arg(path)
            .status()
            .unwrap()
            .success(),
        "mkfifo must succeed"
    );
}

#[cfg(unix)]
fn wait_for_child(child: &mut std::process::Child, secs: u64) -> std::process::ExitStatus {
    use std::time::{Duration, Instant};
    let deadline = Instant::now() + Duration::from_secs(secs);
    loop {
        if let Some(status) = child.try_wait().unwrap() {
            return status;
        }
        if Instant::now() > deadline {
            let _ = child.kill();
            panic!("worker child did not exit within {secs}s");
        }
        std::thread::sleep(Duration::from_millis(10));
    }
}

#[cfg(unix)]
fn spawn_resume_with_fifo(
    out: &std::path::Path,
    fifo: &std::path::Path,
    dir: &std::path::Path,
) -> std::process::Child {
    use std::process::{Command, Stdio};
    let stdout = std::fs::File::create(dir.join("child-stdout.txt")).unwrap();
    let stderr = std::fs::File::create(dir.join("child-stderr.txt")).unwrap();
    Command::new(env!("CARGO_BIN_EXE_omega_factor"))
        .args([
            "resume",
            "-dir",
            out.to_str().unwrap(),
            "-depotkey",
            &hex(&KEY),
            "--resume-manifest",
            &format!("{DEPOT_ID}={}", fifo.display()),
            "-cdn-server",
            "http://127.0.0.1:9",
        ])
        .stdin(Stdio::null())
        .stdout(Stdio::from(stdout))
        .stderr(Stdio::from(stderr))
        .spawn()
        .unwrap()
}

#[cfg(unix)]
#[test]
fn resume_with_omitted_expected_flags_is_bound_to_loaded_snapshot() {
    use std::io::Write;
    use std::sync::atomic::{AtomicBool, Ordering};
    use std::sync::Arc;
    use std::time::{Duration, Instant};

    // Reviewer regression: `resume --resume-manifest` with omitted
    // -expected-job/-expected-intent loads spec A, but if spec B replaces
    // it before the engine takes the install lease, the worker must refuse
    // (bound to the loaded A snapshot) instead of executing A over B. The
    // fifo rendezvous makes the interleaving deterministic: the writer's
    // open returns only after the worker has loaded A and opened the
    // replacement manifest for reading.
    let dir = tempfile::tempdir().unwrap();
    let out = dir.path().join("install");
    let req_a = empty_request(dir.path(), &out, DEPOT_ID, MANIFEST_GID, &["hello.txt"]);
    let valid_a = std::fs::read(&req_a.depots[0].manifest_path).unwrap();
    omega_factor::save_job_spec(&out, &req_a, "running", Some("job-A".into())).unwrap();

    let fifo = dir.path().join("resume-a.fifo");
    make_fifo(&fifo);
    let ready = Arc::new(AtomicBool::new(false));
    let go = Arc::new(AtomicBool::new(false));
    let writer = {
        let fifo = fifo.clone();
        let ready = ready.clone();
        let go = go.clone();
        std::thread::spawn(move || {
            let mut f = std::fs::OpenOptions::new().write(true).open(&fifo).unwrap();
            ready.store(true, Ordering::SeqCst);
            while !go.load(Ordering::SeqCst) {
                std::thread::sleep(Duration::from_millis(5));
            }
            f.write_all(&valid_a).unwrap();
            f.flush().unwrap();
        })
    };
    let mut child = spawn_resume_with_fifo(&out, &fifo, dir.path());
    let deadline = Instant::now() + Duration::from_secs(10);
    while !ready.load(Ordering::SeqCst) {
        if Instant::now() > deadline {
            let _ = child.kill();
            panic!("worker never opened the resume fifo (snapshot load rendezvous failed)");
        }
        std::thread::sleep(Duration::from_millis(5));
    }
    // B replaces the saved spec while the worker is still blocked reading
    // A's replacement manifest, before any install-lease work.
    let req_b = empty_request(dir.path(), &out, DEPOT_ID, 999_999_999, &["b.txt"]);
    omega_factor::save_job_spec(&out, &req_b, "running", Some("job-B".into())).unwrap();
    let spec_b = std::fs::read(out.join(".omega/job.json")).unwrap();
    go.store(true, Ordering::SeqCst);
    writer.join().unwrap();
    let status = wait_for_child(&mut child, 15);
    let stderr = std::fs::read_to_string(dir.path().join("child-stderr.txt")).unwrap();
    assert!(
        !status.success(),
        "stale snapshot resume must refuse after B replaced the spec; stderr: {stderr}"
    );
    assert!(
        stderr.contains("stale resume dispatch")
            && stderr.contains("job-A")
            && stderr.contains("job-B"),
        "stderr must name stale dispatch A-vs-B: {stderr}"
    );
    assert_eq!(
        std::fs::read(out.join(".omega/job.json")).unwrap(),
        spec_b,
        "refused stale resume must not overwrite B's spec"
    );
    assert!(
        !out.join("hello.txt").exists(),
        "stale snapshot A content must not execute over B"
    );
}

#[cfg(unix)]
#[test]
fn resume_with_unbindable_spec_both_ids_absent_refuses_before_reading_inputs() {
    use std::io::Write;
    use std::os::unix::fs::OpenOptionsExt;
    use std::sync::atomic::{AtomicBool, Ordering};
    use std::sync::Arc;

    // Reviewer regression: a saved spec with BOTH job_id and intent absent
    // cannot bind a resume dispatch (expected-* would both copy None and
    // the engine lease checks would skip). The CLI must reject it
    // actionably BEFORE reading any replacement/saved manifest input —
    // proven here by a fifo that must never be opened for reading, plus
    // no spec rewrite, no journal/lock (engine never ran, so no writes
    // and no network).
    let dir = tempfile::tempdir().unwrap();
    let out = dir.path().join("install");
    let req = empty_request(dir.path(), &out, DEPOT_ID, MANIFEST_GID, &["hello.txt"]);
    let valid = std::fs::read(&req.depots[0].manifest_path).unwrap();
    omega_factor::save_job_spec(&out, &req, "running", None).unwrap();
    let loaded = omega_factor::load_job_spec(&out).unwrap();
    assert!(loaded.job_id.is_none(), "fixture spec must have no job_id");
    assert!(
        loaded.install_intent.is_none(),
        "fixture spec must have no intent"
    );
    let spec_before = std::fs::read(out.join(".omega/job.json")).unwrap();

    let fifo = dir.path().join("unbindable.fifo");
    make_fifo(&fifo);
    let opened = Arc::new(AtomicBool::new(false));
    let stop = Arc::new(AtomicBool::new(false));
    let writer = {
        let fifo = fifo.clone();
        let opened = opened.clone();
        let stop = stop.clone();
        std::thread::spawn(move || {
            while !stop.load(Ordering::SeqCst) {
                let mut opts = std::fs::OpenOptions::new();
                opts.write(true)
                    .custom_flags((rustix::fs::OFlags::NONBLOCK).bits() as i32);
                match opts.open(&fifo) {
                    Ok(mut f) => {
                        opened.store(true, Ordering::SeqCst);
                        let _ = f.write_all(&valid);
                        let _ = f.flush();
                        break;
                    }
                    Err(_) => std::thread::sleep(std::time::Duration::from_millis(10)),
                }
            }
        })
    };
    let mut child = spawn_resume_with_fifo(&out, &fifo, dir.path());
    let status = wait_for_child(&mut child, 15);
    stop.store(true, Ordering::SeqCst);
    writer.join().unwrap();
    let stderr = std::fs::read_to_string(dir.path().join("child-stderr.txt")).unwrap();
    assert!(
        !status.success(),
        "unbindable spec (both ids absent) must refuse resume; stderr: {stderr}"
    );
    assert!(
        stderr.contains("unbindable") && stderr.contains("fresh download"),
        "stderr must be actionable (name unbindable spec + fresh-download retry): {stderr}"
    );
    assert!(
        !opened.load(Ordering::SeqCst),
        "replacement manifest input must never be opened/read for an unbindable spec"
    );
    assert_eq!(
        std::fs::read(out.join(".omega/job.json")).unwrap(),
        spec_before,
        "refused unbindable resume must not rewrite the saved spec"
    );
    assert!(
        !out.join(".omega/journal.log").exists() && !out.join(".omega/install.lock").exists(),
        "engine must never run (no journal/lock writes, no network) for an unbindable spec"
    );
    assert!(!out.join("hello.txt").exists());
}

#[cfg(unix)]
#[test]
fn resume_manifest_replacement_bytes_are_bound_not_reread() {
    use std::io::Write;
    use std::sync::atomic::{AtomicBool, Ordering};
    use std::sync::Arc;

    // Reviewer TOCTOU regression: the worker's resume pre-read sees valid
    // identity bytes through the fifo, then a swapped-in payload-only
    // (absent depot/GID) manifest is fed on the engine's re-read. The
    // engine must consume exactly the bytes first read (bound), never
    // re-open the replacement path, and land hello.txt — not evil.txt.
    let dir = tempfile::tempdir().unwrap();
    let out = dir.path().join("install");
    let req_a = empty_request(dir.path(), &out, DEPOT_ID, MANIFEST_GID, &["hello.txt"]);
    let valid_a = std::fs::read(&req_a.depots[0].manifest_path).unwrap();
    omega_factor::save_job_spec(&out, &req_a, "running", Some("job-A".into())).unwrap();

    let fifo = dir.path().join("resume-swap.fifo");
    make_fifo(&fifo);
    let mut child = spawn_resume_with_fifo(&out, &fifo, dir.path());

    let valid_writer = {
        let fifo = fifo.clone();
        let valid_a = valid_a.clone();
        std::thread::spawn(move || {
            let mut f = std::fs::OpenOptions::new().write(true).open(&fifo).unwrap();
            f.write_all(&valid_a).unwrap();
            f.flush().unwrap();
        })
    };
    valid_writer.join().unwrap();

    let evil = serialize_manifest_no_metadata(&[TestFile {
        name: "evil.txt".into(),
        content: Vec::new(),
        chunks: Vec::new(),
    }]);
    let stop = Arc::new(AtomicBool::new(false));
    let evil_writer = {
        let fifo = fifo.clone();
        let stop = stop.clone();
        std::thread::spawn(move || {
            use std::os::unix::fs::OpenOptionsExt;
            // Let the first read fully finish (reader closed) before
            // polling, so this writer can only ever serve a *second*
            // reader (the pre-fix engine re-read).
            std::thread::sleep(std::time::Duration::from_millis(250));
            while !stop.load(Ordering::SeqCst) {
                let mut opts = std::fs::OpenOptions::new();
                opts.write(true)
                    .custom_flags((rustix::fs::OFlags::NONBLOCK).bits() as i32);
                match opts.open(&fifo) {
                    Ok(mut f) => {
                        let _ = f.write_all(&evil);
                        let _ = f.flush();
                        break;
                    }
                    Err(_) => std::thread::sleep(std::time::Duration::from_millis(10)),
                }
            }
        })
    };
    let status = wait_for_child(&mut child, 15);
    stop.store(true, Ordering::SeqCst);
    evil_writer.join().unwrap();
    let stderr = std::fs::read_to_string(dir.path().join("child-stderr.txt")).unwrap();
    assert!(
        status.success(),
        "resume with bound valid replacement bytes must succeed: {stderr}"
    );
    assert!(
        out.join("hello.txt").exists(),
        "the validated first-read manifest (hello.txt) must be the consumed one"
    );
    assert!(
        !out.join("evil.txt").exists(),
        "swapped second-read payload-only manifest must never execute"
    );
    let spec = omega_factor::load_job_spec(&out).unwrap();
    assert_eq!(spec.status, "completed");
    let persisted = &spec.request.depots[0].manifest_path;
    assert!(
        persisted.ends_with("resume-swap.fifo"),
        "validated replacement path is persisted for future resumes: {persisted:?}"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn bound_resume_manifest_bytes_require_exact_identity_before_persist() {
    // Engine ownership for replacements: bound bytes with absent or wrong
    // depot/GID identity (or an unknown depot) refuse under the lease
    // BEFORE the replacement request is persisted (saved spec untouched),
    // while valid bound bytes are consumed exactly as supplied even when
    // the on-disk replacement path holds garbage. Unbound legacy
    // payload-only manifests keep their tolerant fresh-job behavior.
    let dir = tempfile::tempdir().unwrap();
    let out = dir.path().join("install");
    let saved = empty_request(dir.path(), &out, DEPOT_ID, MANIFEST_GID, &["hello.txt"]);
    let valid = std::fs::read(&saved.depots[0].manifest_path).unwrap();
    let absent = serialize_manifest_no_metadata(&[TestFile {
        name: "hello.txt".into(),
        content: Vec::new(),
        chunks: Vec::new(),
    }]);
    let wrong = serialize_manifest_for(
        &[TestFile {
            name: "hello.txt".into(),
            content: Vec::new(),
            chunks: Vec::new(),
        }],
        DEPOT_ID,
        111,
    );
    omega_factor::save_job_spec(&out, &saved, "running", Some("job-bound".into())).unwrap();
    let spec_before = std::fs::read(out.join(".omega/job.json")).unwrap();
    let replacement_path = dir.path().join("replacement.manifest");

    let mut keys = std::collections::HashMap::new();
    keys.insert(DEPOT_ID, hex(&KEY));
    let make_resume = |bound_depot: u32, bytes: Vec<u8>| {
        let mut req = omega_factor::load_job_spec(&out)
            .unwrap()
            .into_request(&keys, None)
            .unwrap();
        req.depots[0].manifest_path = replacement_path.clone();
        req.resume_manifest_bytes.insert(bound_depot, bytes);
        req.expected_job_id = Some("job-bound".into());
        req
    };

    for (label, bound_depot, bytes, needle) in [
        (
            "absent-identity",
            DEPOT_ID,
            absent.clone(),
            "identity does not match",
        ),
        (
            "wrong-gid",
            DEPOT_ID,
            wrong.clone(),
            "identity does not match",
        ),
        ("unknown-depot", 999_999, valid.clone(), "not in this job"),
    ] {
        let err = run_offline(make_resume(bound_depot, bytes))
            .await
            .unwrap_err();
        assert!(
            err.to_string().contains(needle),
            "{label} bound bytes must refuse ({needle}): {err}"
        );
        assert_eq!(
            std::fs::read(out.join(".omega/job.json")).unwrap(),
            spec_before,
            "{label} refusal must leave the saved spec untouched (no persisted replacement)"
        );
    }

    // Valid bound bytes win over garbage at the on-disk replacement path:
    // the engine consumes the bound bytes, never re-opens the path, and
    // only then persists the replacement path.
    std::fs::write(&replacement_path, b"not a manifest").unwrap();
    let ok = run_offline(make_resume(DEPOT_ID, valid.clone()))
        .await
        .unwrap();
    assert!(ok.success(), "valid bound bytes must execute: {ok:?}");
    assert!(out.join("hello.txt").exists());
    let spec = omega_factor::load_job_spec(&out).unwrap();
    assert_eq!(spec.status, "completed");
    assert_eq!(spec.request.depots[0].manifest_path, replacement_path);

    // Unbound legacy payload-only (absent-identity) manifests remain
    // tolerated on the fresh path.
    let out2 = dir.path().join("install2");
    let legacy_path = dir.path().join("legacy.manifest");
    std::fs::write(&legacy_path, &absent).unwrap();
    let mut fresh = JobRequest::new(480, out2.clone());
    fresh.depots = vec![DepotSpec {
        depot_id: DEPOT_ID,
        manifest_id: MANIFEST_GID,
        manifest_path: legacy_path,
        key_hex: hex(&KEY),
    }];
    assert!(
        run_offline(fresh).await.unwrap().success(),
        "unbound absent-identity manifest keeps legacy tolerant behavior"
    );
    assert!(out2.join("hello.txt").exists());
}

struct SwapFixture {
    v1_manifest: Vec<u8>,
    v2_manifest: Vec<u8>,
    wires: Vec<(ChunkId, Vec<u8>)>,
    ab: Vec<u8>,
    ba: Vec<u8>,
}

fn swap_fixture() -> SwapFixture {
    let a = pattern(201, 8_192);
    let b = pattern(202, 8_192);
    let (id_a, wire_a) = make_wire_chunk(&a);
    let (id_b, wire_b) = make_wire_chunk(&b);
    let chunk = |id: ChunkId, data: &[u8], offset: u64| {
        (id, SteamAdler32::compute(data).0, data.len() as u32, offset)
    };
    let ab = [a.clone(), b.clone()].concat();
    let ba = [b.clone(), a.clone()].concat();
    let v1 = serialize_manifest_for(
        &[TestFile {
            name: "swap.bin".into(),
            content: ab.clone(),
            chunks: vec![chunk(id_a, &a, 0), chunk(id_b, &b, a.len() as u64)],
        }],
        DEPOT_ID,
        111,
    );
    let v2 = serialize_manifest_for(
        &[TestFile {
            name: "swap.bin".into(),
            content: ba.clone(),
            chunks: vec![chunk(id_b, &b, 0), chunk(id_a, &a, b.len() as u64)],
        }],
        DEPOT_ID,
        222,
    );
    SwapFixture {
        v1_manifest: v1,
        v2_manifest: v2,
        wires: vec![(id_a, wire_a), (id_b, wire_b)],
        ab,
        ba,
    }
}

fn swap_req(
    out: &std::path::Path,
    manifest_path: &std::path::Path,
    gid: u64,
    server: &MockServer,
    non_atomic: bool,
) -> JobRequest {
    let mut req = JobRequest::new(480, out.to_path_buf());
    req.depots = vec![DepotSpec {
        depot_id: DEPOT_ID,
        manifest_id: gid,
        manifest_path: manifest_path.to_path_buf(),
        key_hex: hex(&KEY),
    }];
    req.non_atomic = non_atomic;
    req.servers = ServerSource::Explicit(vec![Server::parse_explicit(&format!(
        "http://{}",
        server.address()
    ))
    .unwrap()]);
    req
}

/// Installs [A,B], then attempts the [B,A] reorder (same-inode moved-chunk
/// reuse). Returns (destination bytes, reorder result, saved spec status).
async fn swap_scenario(
    non_atomic: bool,
) -> (
    Vec<u8>,
    omega_factor::Result<omega_factor::JobReport>,
    String,
) {
    let fx = swap_fixture();
    let dir = tempfile::tempdir().unwrap();
    let out = dir.path().join("install");
    let m1 = dir.path().join(format!("{DEPOT_ID}_111.manifest"));
    let m2 = dir.path().join(format!("{DEPOT_ID}_222.manifest"));
    std::fs::write(&m1, &fx.v1_manifest).unwrap();
    std::fs::write(&m2, &fx.v2_manifest).unwrap();
    let server = MockServer::start().await;
    mount_chunks(&server, &fx.wires).await;

    let r1 = run_offline(swap_req(&out, &m1, 111, &server, false))
        .await
        .unwrap();
    assert!(r1.success(), "v1 install failed: {r1:?}");
    assert_eq!(std::fs::read(out.join("swap.bin")).unwrap(), fx.ab);

    let attempt = run_offline(swap_req(&out, &m2, 222, &server, non_atomic)).await;
    let bytes = std::fs::read(out.join("swap.bin")).unwrap_or_default();
    let status = omega_factor::load_job_spec(&out)
        .map(|s| s.status)
        .unwrap_or_else(|_| "<unreadable>".to_owned());
    (bytes, attempt, status)
}

#[tokio::test(flavor = "multi_thread")]
async fn priority1_atomic_reorder_succeeds_but_non_atomic_rejects_unchanged() {
    let fx = swap_fixture();

    let (bytes, attempt, _status) = swap_scenario(false).await;
    let report = attempt.expect("atomic reorder must run");
    assert!(report.success(), "atomic reorder failed: {report:?}");
    assert_eq!(bytes, fx.ba, "atomic [A,B]->[B,A] reorder must succeed");

    let (bytes, attempt, status) = swap_scenario(true).await;
    match &attempt {
        Err(e) => {
            let msg = e.to_string();
            assert!(
                msg.contains("non-atomic"),
                "rejection must name -non-atomic: {msg}"
            );
            assert!(
                msg.to_lowercase().contains("atomic"),
                "rejection must explain the atomic retry: {msg}"
            );
        }
        Ok(r) => {
            panic!("non-atomic mode must be rejected before touching the install, got {r:?}")
        }
    }
    assert_eq!(
        bytes, fx.ab,
        "rejected non-atomic reorder must leave destination bytes unchanged (not deleted/corrupt)"
    );
    assert_eq!(
        status, "completed",
        "rejected attempt must not overwrite the v1 completed spec"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn priority1_cli_resume_rejects_restored_non_atomic_spec_without_touching_install() {
    let fx = swap_fixture();
    let server = MockServer::start().await;
    mount_chunks(&server, &fx.wires).await;
    let dir = tempfile::tempdir().unwrap();
    let out = dir.path().join("install");
    let m1 = dir.path().join(format!("{DEPOT_ID}_111.manifest"));
    std::fs::write(&m1, &fx.v1_manifest).unwrap();
    let r1 = run_offline(swap_req(&out, &m1, 111, &server, false))
        .await
        .unwrap();
    assert!(r1.success());

    let spec_path = out.join(".omega/job.json");
    let raw = std::fs::read_to_string(&spec_path).unwrap();
    assert!(raw.contains("\"non_atomic\": false"), "{raw}");
    std::fs::write(
        &spec_path,
        raw.replace("\"non_atomic\": false", "\"non_atomic\": true"),
    )
    .unwrap();
    let flipped = std::fs::read(&spec_path).unwrap();

    let denied = run_cli_resume(&out, &[]);
    assert!(
        !denied.status.success(),
        "restored non-atomic spec must be rejected, not executed"
    );
    let stderr = String::from_utf8_lossy(&denied.stderr);
    assert!(
        stderr.contains("non-atomic"),
        "stderr must name -non-atomic: {stderr}"
    );
    assert!(
        stderr.to_lowercase().contains("atomic"),
        "stderr must explain retrying atomically: {stderr}"
    );
    assert_eq!(std::fs::read(out.join("swap.bin")).unwrap(), fx.ab);
    assert_eq!(
        std::fs::read(&spec_path).unwrap(),
        flipped,
        "rejected restored-spec resume must not touch the saved spec"
    );

    // Supplied -non-atomic against an atomic saved spec is likewise rejected.
    std::fs::write(
        &spec_path,
        String::from_utf8_lossy(&flipped).replace("\"non_atomic\": true", "\"non_atomic\": false"),
    )
    .unwrap();
    let atomic_spec = std::fs::read(&spec_path).unwrap();
    let denied2 = run_cli_resume(&out, &["-non-atomic"]);
    assert!(
        !denied2.status.success(),
        "supplied -non-atomic resume must be rejected"
    );
    assert_eq!(std::fs::read(out.join("swap.bin")).unwrap(), fx.ab);
    assert_eq!(std::fs::read(&spec_path).unwrap(), atomic_spec);
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum TerminalObstruction {
    CompactionTmp,
    /// Make `.omega` read-only mid-transfer: the stale `running` spec file
    /// written at job start is preserved untouched, but every new file the
    /// terminal housekeeping needs (spec tmp, compaction tmp) fails.
    OmegaDirReadonly,
}

struct ObstructTerminalOnFetch {
    omega: PathBuf,
    wire: Vec<u8>,
    obstruction: TerminalObstruction,
}

impl wiremock::Respond for ObstructTerminalOnFetch {
    fn respond(&self, _: &wiremock::Request) -> ResponseTemplate {
        match self.obstruction {
            TerminalObstruction::CompactionTmp => {
                let _ = std::fs::create_dir(self.omega.join("journal.log.tmp"));
            }
            TerminalObstruction::OmegaDirReadonly => {
                #[cfg(unix)]
                {
                    use std::os::unix::fs::PermissionsExt;
                    let _ = std::fs::set_permissions(
                        &self.omega,
                        std::fs::Permissions::from_mode(0o555),
                    );
                }
                #[cfg(not(unix))]
                {
                    let p = self.omega.join("job.json");
                    let _ = std::fs::remove_file(&p);
                    let _ = std::fs::create_dir(&p);
                }
            }
        }
        ResponseTemplate::new(200).set_body_bytes(self.wire.clone())
    }
}

/// One-chunk job whose CDN responder obstructs terminal housekeeping
/// mid-transfer (after the install lease/journal are open), deterministically:
/// either the journal compaction tmp path, or the `.omega` directory made
/// read-only so the final spec save fails while the stale `running` spec
/// file itself is preserved.
async fn terminal_obstruction_scenario(
    obstruction: TerminalObstruction,
) -> (
    omega_factor::Result<omega_factor::JobReport>,
    Vec<u8>,
    Vec<u8>,
    Vec<omega_factor::journal::Record>,
    String,
    Vec<omega_factor::IncompleteDepot>,
) {
    let payload = pattern(93, 4_096);
    let (cid, wire) = make_wire_chunk(&payload);
    let manifest_bytes = serialize_manifest(&[TestFile {
        name: "app.bin".into(),
        content: payload.clone(),
        chunks: vec![(
            cid,
            SteamAdler32::compute(&payload).0,
            payload.len() as u32,
            0,
        )],
    }]);
    let dir = tempfile::tempdir().unwrap();
    let out = dir.path().join("install");
    let manifest_path = dir
        .path()
        .join(format!("{DEPOT_ID}_{MANIFEST_GID}.manifest"));
    std::fs::write(&manifest_path, &manifest_bytes).unwrap();

    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .and(path(format!("/depot/{DEPOT_ID}/chunk/{cid}")))
        .respond_with(ObstructTerminalOnFetch {
            omega: out.join(".omega"),
            wire,
            obstruction,
        })
        .mount(&server)
        .await;

    let mut req = JobRequest::new(480, out.clone());
    req.depots = vec![DepotSpec {
        depot_id: DEPOT_ID,
        manifest_id: MANIFEST_GID,
        manifest_path,
        key_hex: hex(&KEY),
    }];
    req.servers = ServerSource::Explicit(vec![Server::parse_explicit(&format!(
        "http://{}",
        server.address()
    ))
    .unwrap()]);

    let result = run_offline(req).await;
    // Restore `.omega` writability so assertions/tempdir cleanup can read
    // and remove state regardless of the obstruction used.
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let _ =
            std::fs::set_permissions(out.join(".omega"), std::fs::Permissions::from_mode(0o755));
    }
    let bytes = std::fs::read(out.join("app.bin")).unwrap_or_default();
    let (records, _) = journal::replay(&out.join(".omega/journal.log")).unwrap_or_default();
    let status = omega_factor::load_job_spec(&out)
        .map(|s| s.status)
        .unwrap_or_else(|_| "<unreadable>".to_owned());
    let incomplete = omega_factor::find_incomplete_jobs(&out);
    (result, payload, bytes, records, status, incomplete)
}

#[tokio::test(flavor = "multi_thread")]
async fn priority1_terminal_compaction_failure_is_warning_not_fatal_after_durable_completion() {
    let (result, payload, bytes, records, status, incomplete) =
        terminal_obstruction_scenario(TerminalObstruction::CompactionTmp).await;
    let report = result.expect(
        "compaction failure after all depots durably completed must be a warning, not fatal",
    );
    assert!(report.success(), "report: {report:?}");
    assert_eq!(bytes, payload);
    assert_eq!(status, "completed");
    assert!(
        records.iter().any(|r| r.kind == "depot_completed"),
        "per-depot durable completion must be in the journal: {records:?}"
    );
    assert!(
        records.iter().any(|r| r.kind == "job_finished"),
        "fallback must leave a durable job_finished record: {records:?}"
    );
    assert!(
        incomplete.is_empty(),
        "completed depots must not resurrect as incomplete: {incomplete:?}"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn priority1_terminal_spec_save_failure_is_warning_not_fatal_after_durable_completion() {
    let (result, payload, bytes, records, status, incomplete) =
        terminal_obstruction_scenario(TerminalObstruction::OmegaDirReadonly).await;
    let report = result
        .expect("final spec-save failure after durable completion must be a warning, not fatal");
    assert!(report.success(), "report: {report:?}");
    assert_eq!(bytes, payload);
    assert_eq!(
        status, "running",
        "the stale running spec written at job start must be preserved (audited state: content correct, spec still running, .omega read-only blocked the final save)"
    );
    assert!(
        records.iter().any(|r| r.kind == "depot_completed"),
        "per-depot durable completion must be in the journal: {records:?}"
    );
    assert!(
        records.iter().any(|r| r.kind == "job_finished"),
        "fallback-appended journal must carry durable job_finished for reconciliation: {records:?}"
    );
    assert!(
        incomplete.is_empty(),
        "completed depots must not resurrect as incomplete: {incomplete:?}"
    );
}

// ---------------------------------------------------------------------------
// Omega bandwidth policy: initial speed cap, persistence, resume provenance.
// ---------------------------------------------------------------------------

/// Incompressible deterministic bytes (xorshift64): the wire chunk tracks
/// the plaintext size, so loopback elapsed time measures the throttle
/// rate instead of a compression artifact.
fn random_bytes(seed: u64, n: usize) -> Vec<u8> {
    let mut state = seed.wrapping_add(0x9E37_79B9_7F4A_7C15).max(1);
    (0..n)
        .map(|_| {
            state ^= state << 13;
            state ^= state >> 7;
            state ^= state << 17;
            (state >> 32) as u8
        })
        .collect()
}

/// One file of four 192 KiB incompressible chunks (~768 KiB of wire).
#[allow(clippy::type_complexity)]
fn speed_fixture() -> (Vec<u8>, Vec<(ChunkId, Vec<u8>)>, Vec<u8>) {
    let mut content = Vec::new();
    let mut wires = Vec::new();
    let mut chunks = Vec::new();
    let mut offset = 0u64;
    for i in 0..4u64 {
        let part = random_bytes(0x5EED + i, 192 * 1024);
        let (id, wire) = make_wire_chunk(&part);
        chunks.push((
            id,
            SteamAdler32::compute(&part).0,
            part.len() as u32,
            offset,
        ));
        offset += part.len() as u64;
        wires.push((id, wire));
        content.extend_from_slice(&part);
    }
    let manifest = serialize_manifest(&[TestFile {
        name: "blob.bin".into(),
        content: content.clone(),
        chunks,
    }]);
    (manifest, wires, content)
}

#[tokio::test(flavor = "multi_thread")]
async fn initial_speed_limit_throttles_loopback_from_first_byte_and_persists() {
    use std::time::{Duration, Instant};

    let (manifest_bytes, wires, expected) = speed_fixture();
    let wire_total: usize = wires.iter().map(|(_, w)| w.len()).sum();
    assert!(wire_total > 700_000, "fixture wire too small: {wire_total}");

    // Rotation: the first explicit server always 403s, so fetches rotate
    // to the good server mid-job; the single global limiter must still
    // hold the configured rate across the rotation.
    let bad = MockServer::start().await;
    Mock::given(method("GET"))
        .and(path_regex(format!("/depot/{DEPOT_ID}/chunk/.*")))
        .respond_with(ResponseTemplate::new(403))
        .expect(1..=10)
        .mount(&bad)
        .await;
    let good = MockServer::start().await;
    mount_chunks(&good, &wires).await;

    let dir = tempfile::tempdir().unwrap();
    let manifest_path = dir
        .path()
        .join(format!("{DEPOT_ID}_{MANIFEST_GID}.manifest"));
    std::fs::write(&manifest_path, &manifest_bytes).unwrap();
    let out_dir = dir.path().join("out");

    const CAP: u64 = 262_144; // 256 KiB/s -> ~3s for ~768 KiB of wire
    let mut req = JobRequest::new(480, out_dir.clone());
    req.depots = vec![DepotSpec {
        depot_id: DEPOT_ID,
        manifest_id: MANIFEST_GID,
        manifest_path,
        key_hex: hex(&KEY),
    }];
    req.max_concurrency = 4;
    req.speed_limit_bps = Some(CAP);
    req.servers = ServerSource::Explicit(vec![
        Server::parse_explicit(&format!("http://{}", bad.address())).unwrap(),
        Server::parse_explicit(&format!("http://{}", good.address())).unwrap(),
    ]);

    // Control starts UNLIMITED (the historical library shape): the job
    // request's initial cap must be applied by the engine before the
    // first network read, not left to a post-spawn caller race.
    let control = Control::new(4);
    assert_eq!(control.speed_limit(), 0);
    let (tx, drain) = drain_events();
    let t0 = Instant::now();
    let report = omega_factor::run_job(req, control.clone(), tx)
        .await
        .expect("capped job runs");
    let elapsed = t0.elapsed();
    let events = drain.await.unwrap();
    bad.verify().await;

    assert!(report.success(), "report: {report:?}");
    assert_eq!(control.speed_limit(), CAP, "engine must apply the cap");
    // Actual loopback throughput over a sufficient interval: unlimited
    // loopback would land this in well under a second; the 256 KiB/s cap
    // (minus at most one 64 KiB burst allowance) must take ~3s.
    assert!(
        elapsed >= Duration::from_millis(2000),
        "initial cap did not throttle from the first byte: {elapsed:?} for {wire_total} wire bytes at {CAP} B/s"
    );
    let avg_bps = report.wire_bytes as f64 / elapsed.as_secs_f64();
    assert!(
        avg_bps <= CAP as f64 * 1.6,
        "average loopback rate {avg_bps} B/s exceeds cap {CAP} B/s by too much over {elapsed:?}"
    );
    assert_eq!(std::fs::read(out_dir.join("blob.bin")).unwrap(), expected);

    // Truthful telemetry: JobStarted carries the configured cap from the
    // very first event; Progress keeps reporting it live.
    let started = events.iter().find_map(|e| {
        if let OmegaEvent::JobStarted {
            speed_limit_bps,
            current_concurrency,
            requested_cell_id,
            ..
        } = e
        {
            Some((*speed_limit_bps, *current_concurrency, *requested_cell_id))
        } else {
            None
        }
    });
    assert_eq!(started, Some((CAP, 4, 0)));
    assert!(events.iter().any(|e| matches!(
        e,
        OmegaEvent::Progress { speed_limit_bps, .. } if *speed_limit_bps == CAP
    )));

    // The cap persists as a plain request setting (no key/proxy secrets).
    let spec = omega_factor::load_job_spec(&out_dir).unwrap();
    assert_eq!(spec.request.speed_limit_bps, CAP);
    let raw = std::fs::read_to_string(omega_factor::jobspec::spec_path(&out_dir)).unwrap();
    assert!(raw.contains("\"speed_limit_bps\": 262144"), "{raw}");
    assert!(!raw.contains(&hex(&KEY)), "depot key must not persist");
}

#[tokio::test(flavor = "multi_thread")]
async fn initialized_control_cap_is_authoritative_and_persisted() {
    // One source of truth: a Control initialized at construction (the
    // CLI shape) wins over a differing request override, and the
    // Control's effective value is what JobStarted reports and the
    // spec persists. The request's 1 B/s would take minutes if applied;
    // the initialized 10 MB/s Control must complete immediately.
    let (manifest_bytes, wires, _expected) = build_fixture();
    let server = MockServer::start().await;
    mount_chunks(&server, &wires).await;

    let dir = tempfile::tempdir().unwrap();
    let manifest_path = dir
        .path()
        .join(format!("{DEPOT_ID}_{MANIFEST_GID}.manifest"));
    std::fs::write(&manifest_path, &manifest_bytes).unwrap();
    let out_dir = dir.path().join("out");

    let mut req = JobRequest::new(480, out_dir.clone());
    req.depots = vec![DepotSpec {
        depot_id: DEPOT_ID,
        manifest_id: MANIFEST_GID,
        manifest_path,
        key_hex: hex(&KEY),
    }];
    req.speed_limit_bps = Some(1);
    req.servers = ServerSource::Explicit(vec![Server::parse_explicit(&format!(
        "http://{}",
        server.address()
    ))
    .unwrap()]);

    let control = Control::new_with_speed_limit(4, 10_000_000);
    let (tx, drain) = drain_events();
    let report = tokio::time::timeout(
        std::time::Duration::from_secs(10),
        omega_factor::run_job(req, control.clone(), tx),
    )
    .await
    .expect("initialized Control cap must win over the request override")
    .expect("job runs");
    let events = drain.await.unwrap();
    assert!(report.success(), "report: {report:?}");
    assert_eq!(control.speed_limit(), 10_000_000);
    assert!(events.iter().any(|e| matches!(
        e,
        OmegaEvent::JobStarted {
            speed_limit_bps: 10_000_000,
            ..
        }
    )));
    let spec = omega_factor::load_job_spec(&out_dir).unwrap();
    assert_eq!(
        spec.request.speed_limit_bps, 10_000_000,
        "persisted spec must carry the one resolved effective cap"
    );
}

/// Spawn the binary in --machine mode with piped stdin/stdout; returns the
/// child plus a line channel for its NDJSON events.
fn spawn_machine_worker(
    args: &[String],
) -> (
    std::process::Child,
    std::process::ChildStdin,
    std::sync::mpsc::Receiver<String>,
) {
    use std::io::{BufRead, BufReader};
    use std::process::{Command, Stdio};
    let mut child = Command::new(env!("CARGO_BIN_EXE_omega_factor"))
        .args(args)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .expect("worker spawns");
    let stdin = child.stdin.take().expect("piped stdin");
    let stdout = child.stdout.take().expect("piped stdout");
    let (tx, rx) = std::sync::mpsc::channel::<String>();
    std::thread::spawn(move || {
        let reader = BufReader::new(stdout);
        for line in reader.lines() {
            let Ok(line) = line else { break };
            if tx.send(line).is_err() {
                break;
            }
        }
    });
    (child, stdin, rx)
}

fn recv_line_until(
    rx: &std::sync::mpsc::Receiver<String>,
    needle: &str,
    timeout: std::time::Duration,
) -> String {
    let deadline = std::time::Instant::now() + timeout;
    loop {
        let remaining = deadline.saturating_duration_since(std::time::Instant::now());
        assert!(!remaining.is_zero(), "timed out waiting for '{needle}'");
        let line = rx
            .recv_timeout(remaining)
            .unwrap_or_else(|e| panic!("waiting for '{needle}': {e}"));
        if line.contains(needle) {
            return line;
        }
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn cli_speed_limit_applies_before_first_read_and_cancel_while_throttled() {
    use std::io::Write;
    use std::time::{Duration, Instant};

    let (manifest_bytes, wires, _expected) = speed_fixture();
    let server = MockServer::start().await;
    mount_chunks(&server, &wires).await;

    let dir = tempfile::tempdir().unwrap();
    let manifest_path = dir
        .path()
        .join(format!("{DEPOT_ID}_{MANIFEST_GID}.manifest"));
    std::fs::write(&manifest_path, &manifest_bytes).unwrap();
    let out_dir = dir.path().join("out");

    let args: Vec<String> = vec![
        "--machine".into(),
        "-auto-downloads".into(),
        "-speed-limit".into(),
        "262144".into(),
        "-app".into(),
        "480".into(),
        "-depot".into(),
        DEPOT_ID.to_string(),
        "-manifest".into(),
        MANIFEST_GID.to_string(),
        "-manifestfile".into(),
        manifest_path.to_str().unwrap().into(),
        "-depotkey".into(),
        hex(&KEY),
        "-dir".into(),
        out_dir.to_str().unwrap().into(),
        "-cdn-server".into(),
        format!("http://{}", server.address()),
    ];
    let (mut child, mut stdin, rx) = spawn_machine_worker(&args);

    // JobStarted is emitted only after durable spec/journal start; its
    // speed_limit_bps must already be the CLI cap — i.e. configured
    // before any chunk read, not raced in afterwards via stdin.
    let started = recv_line_until(&rx, "\"job_started\"", Duration::from_secs(10));
    assert!(
        started.contains("\"speed_limit_bps\":262144"),
        "JobStarted must carry the initial CLI cap: {started}"
    );
    assert!(
        started.contains("\"current_concurrency\":16"),
        "internal default concurrency (no -max-downloads from caller) must be 16: {started}"
    );

    // Pause holds the throttled transfer: no job_finished while paused.
    writeln!(stdin, "{{\"cmd\":\"pause\"}}").unwrap();
    stdin.flush().unwrap();
    std::thread::sleep(Duration::from_millis(600));
    assert!(
        child.try_wait().unwrap().is_none(),
        "paused throttled job must still be running"
    );

    // Resume, then cancel while throttled: must exit promptly (not after
    // the multi-second capped transfer would finish) with a resumable
    // failed spec that preserved the cap.
    writeln!(stdin, "{{\"cmd\":\"resume\"}}").unwrap();
    stdin.flush().unwrap();
    std::thread::sleep(Duration::from_millis(200));
    let t_cancel = Instant::now();
    writeln!(stdin, "{{\"cmd\":\"cancel\"}}").unwrap();
    stdin.flush().unwrap();
    let status = wait_for_child(&mut child, 10);
    assert!(
        t_cancel.elapsed() < Duration::from_secs(5),
        "cancel during throttle must be prompt: {:?}",
        t_cancel.elapsed()
    );
    assert_eq!(status.code(), Some(2), "cancelled job exits 2");
    let spec = omega_factor::load_job_spec(&out_dir).unwrap();
    assert_eq!(spec.status, "failed");
    assert_eq!(
        spec.request.speed_limit_bps, 262_144,
        "CLI cap must persist on the interrupted job for resume"
    );
    assert_eq!(spec.request.max_concurrency, 16);
    assert_eq!(spec.request.auto_concurrency, Some((2, 16)));
}

#[tokio::test(flavor = "multi_thread")]
async fn cli_early_queued_stdin_speed_zero_is_not_reset_by_engine() {
    use std::io::Write;
    use std::time::Duration;

    // The initial CLI cap is initialized exactly once before live
    // commands are accepted. A set_speed_limit(0) queued on stdin from
    // the very start must survive engine startup: it must not be
    // overwritten back to the CLI request cap (which also keeps the
    // persisted spec and JobStarted reporting one effective source).
    let (manifest_bytes, wires, _expected) = speed_fixture();
    let server = MockServer::start().await;
    mount_chunks(&server, &wires).await;

    let dir = tempfile::tempdir().unwrap();
    let manifest_path = dir
        .path()
        .join(format!("{DEPOT_ID}_{MANIFEST_GID}.manifest"));
    std::fs::write(&manifest_path, &manifest_bytes).unwrap();
    let out_dir = dir.path().join("out");

    let args: Vec<String> = vec![
        "--machine".into(),
        "-speed-limit".into(),
        "262144".into(),
        "-app".into(),
        "480".into(),
        "-depot".into(),
        DEPOT_ID.to_string(),
        "-manifest".into(),
        MANIFEST_GID.to_string(),
        "-manifestfile".into(),
        manifest_path.to_str().unwrap().into(),
        "-depotkey".into(),
        hex(&KEY),
        "-dir".into(),
        out_dir.to_str().unwrap().into(),
        "-cdn-server".into(),
        format!("http://{}", server.address()),
    ];
    let (mut child, mut stdin, rx) = spawn_machine_worker(&args);
    writeln!(stdin, "{{\"cmd\":\"set_speed_limit\",\"value\":0}}").unwrap();
    stdin.flush().unwrap();

    // Deterministic synchronization: wait until an emitted event
    // (JobStarted or a later Progress) reports the live-applied 0.
    // The engine must never reset it back to the CLI request cap, so
    // every telemetry line from that point on carries 0.
    let effective = recv_line_until(&rx, "\"speed_limit_bps\":0", Duration::from_secs(10));
    assert!(
        effective.contains("job_started") || effective.contains("progress"),
        "early stdin set_speed_limit(0) must become effective: {effective}"
    );
    let _ = writeln!(stdin, "{{\"cmd\":\"cancel\"}}");
    let _ = stdin.flush();
    let _ = wait_for_child(&mut child, 10);
    let spec = omega_factor::load_job_spec(&out_dir).unwrap();
    assert_eq!(
        spec.request.speed_limit_bps, 0,
        "persisted spec must carry the one effective cap (stdin 0), not the reset CLI request"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn cli_resume_preserves_saved_speed_limit_and_explicit_zero_clears_it() {
    use std::time::{Duration, Instant};

    let (manifest_bytes, wires, expected) = speed_fixture();
    let server = MockServer::start().await;
    mount_chunks(&server, &wires).await;

    let dir = tempfile::tempdir().unwrap();
    let manifest_path = dir
        .path()
        .join(format!("{DEPOT_ID}_{MANIFEST_GID}.manifest"));
    std::fs::write(&manifest_path, &manifest_bytes).unwrap();
    let out_dir = dir.path().join("out");

    // Seed a resumable saved spec carrying a cap (library writer, same
    // shape a cancelled -speed-limit job leaves behind).
    let mut seed = JobRequest::new(480, out_dir.clone());
    seed.depots = vec![DepotSpec {
        depot_id: DEPOT_ID,
        manifest_id: MANIFEST_GID,
        manifest_path: manifest_path.clone(),
        key_hex: hex(&KEY),
    }];
    seed.speed_limit_bps = Some(262_144);
    seed.servers = ServerSource::Explicit(vec![Server::parse_explicit(&format!(
        "http://{}",
        server.address()
    ))
    .unwrap()]);
    omega_factor::save_job_spec(&out_dir, &seed, "running", Some("job-seed".into())).unwrap();

    // Missing -speed-limit on resume: saved cap preserved AND applied
    // from the first byte of the resumed attempt (throttled loopback).
    let t0 = Instant::now();
    let resumed = run_worker_args(&[
        "resume".into(),
        "--machine".into(),
        "-dir".into(),
        out_dir.to_str().unwrap().into(),
        "-depotkey".into(),
        hex(&KEY),
        "--ignore-stdin-eof".into(),
    ]);
    let elapsed = t0.elapsed();
    assert!(
        resumed.status.success(),
        "resume must succeed: {}",
        String::from_utf8_lossy(&resumed.stderr)
    );
    let stdout = String::from_utf8_lossy(&resumed.stdout);
    assert!(
        stdout.contains("\"speed_limit_bps\":262144"),
        "resumed JobStarted must carry the preserved saved cap: {stdout}"
    );
    assert!(
        elapsed >= Duration::from_millis(1500),
        "resumed attempt must apply the saved cap from its first byte: {elapsed:?}"
    );
    assert_eq!(std::fs::read(out_dir.join("blob.bin")).unwrap(), expected);
    let spec = omega_factor::load_job_spec(&out_dir).unwrap();
    assert_eq!(spec.request.speed_limit_bps, 262_144);

    // Explicit -speed-limit 0 on resume clears the saved cap (provenance:
    // supplied flag wins, including the unlimited sentinel).
    let cleared = run_worker_args(&[
        "resume".into(),
        "--machine".into(),
        "-dir".into(),
        out_dir.to_str().unwrap().into(),
        "-depotkey".into(),
        hex(&KEY),
        "--ignore-stdin-eof".into(),
        "-speed-limit".into(),
        "0".into(),
    ]);
    assert!(
        cleared.status.success(),
        "zero-override resume must succeed: {}",
        String::from_utf8_lossy(&cleared.stderr)
    );
    let stdout = String::from_utf8_lossy(&cleared.stdout);
    assert!(
        stdout.contains("\"speed_limit_bps\":0"),
        "zero override must report unlimited in JobStarted: {stdout}"
    );
    let spec = omega_factor::load_job_spec(&out_dir).unwrap();
    assert_eq!(
        spec.request.speed_limit_bps, 0,
        "explicit -speed-limit 0 must clear the saved cap"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn worker_regex_intent_rejects_broadened_filter_and_accepts_exact_match() {
    let wanted = b"wanted content".to_vec();
    let extra = b"extra unwanted content".to_vec();
    let (wanted_id, wanted_wire) = make_wire_chunk(&wanted);
    let (extra_id, extra_wire) = make_wire_chunk(&extra);
    let manifest_bytes = serialize_manifest(&[
        TestFile {
            name: "wanted.txt".into(),
            content: wanted.clone(),
            chunks: vec![(
                wanted_id,
                SteamAdler32::compute(&wanted).0,
                wanted.len() as u32,
                0,
            )],
        },
        TestFile {
            name: "extra.bin".into(),
            content: extra.clone(),
            chunks: vec![(
                extra_id,
                SteamAdler32::compute(&extra).0,
                extra.len() as u32,
                0,
            )],
        },
    ]);

    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .and(path(format!("/depot/{DEPOT_ID}/chunk/{wanted_id}")))
        .respond_with(ResponseTemplate::new(200).set_body_bytes(wanted_wire))
        .mount(&server)
        .await;
    Mock::given(method("GET"))
        .and(path(format!("/depot/{DEPOT_ID}/chunk/{extra_id}")))
        .respond_with(ResponseTemplate::new(200).set_body_bytes(extra_wire))
        .mount(&server)
        .await;

    let dir = tempfile::tempdir().unwrap();
    let manifest_path = dir
        .path()
        .join(format!("{DEPOT_ID}_{MANIFEST_GID}.manifest"));
    std::fs::write(&manifest_path, &manifest_bytes).unwrap();
    let out_dir = dir.path().join("out");
    std::fs::create_dir_all(&out_dir).unwrap();

    let mut intent = ack_regression_intent("intent-regex-1", MANIFEST_GID);
    intent.selected_files = vec![r"regex:^wanted\.txt$".to_owned()];
    let intent_path = dir.path().join("staged_intent.json");
    std::fs::write(&intent_path, serde_json::to_vec(&intent).unwrap()).unwrap();

    // 1. Broadened regex filter must be rejected BEFORE creating any output or .omega state.
    let bad_fl = dir.path().join("broad.txt");
    std::fs::write(&bad_fl, "regex:.*\n").unwrap();
    let mut bad_args = plain_download_args(&out_dir, MANIFEST_GID, &manifest_path, false);
    bad_args.extend([
        "-cdn-server".into(),
        format!("http://{}", server.address()),
        "-intent".into(),
        intent_path.to_str().unwrap().into(),
        "-filelist".into(),
        bad_fl.to_str().unwrap().into(),
    ]);
    let bad_res = run_worker_args(&bad_args);
    assert!(
        !bad_res.status.success(),
        "broadened regex filter must fail closed: {}",
        String::from_utf8_lossy(&bad_res.stdout)
    );
    let bad_out = format!(
        "{}\n{}",
        String::from_utf8_lossy(&bad_res.stdout),
        String::from_utf8_lossy(&bad_res.stderr)
    );
    assert!(bad_out.contains("does not match"), "{bad_out}");
    assert!(!out_dir.join("wanted.txt").exists());
    assert!(!out_dir.join("extra.bin").exists());
    assert!(!out_dir.join(".omega/job.json").exists());

    // 2. Exact matching regex filter succeeds and installs only wanted.txt.
    let good_fl = dir.path().join("exact.txt");
    std::fs::write(&good_fl, "regex:^wanted\\.txt$\n").unwrap();
    let mut good_args = plain_download_args(&out_dir, MANIFEST_GID, &manifest_path, false);
    good_args.extend([
        "-cdn-server".into(),
        format!("http://{}", server.address()),
        "-intent".into(),
        intent_path.to_str().unwrap().into(),
        "-filelist".into(),
        good_fl.to_str().unwrap().into(),
    ]);
    let good_res = run_worker_args(&good_args);
    assert!(
        good_res.status.success(),
        "matching regex filter must succeed: {}\n{}",
        String::from_utf8_lossy(&good_res.stdout),
        String::from_utf8_lossy(&good_res.stderr)
    );
    assert_eq!(std::fs::read(out_dir.join("wanted.txt")).unwrap(), wanted);
    assert!(
        !out_dir.join("extra.bin").exists(),
        "extra.bin must remain excluded"
    );
    let saved_fl = std::fs::read_to_string(out_dir.join(".omega/filelist.txt")).unwrap();
    assert_eq!(saved_fl, "regex:^wanted\\.txt$\n");
}

async fn mock_directory_server(cdn_addr: std::net::SocketAddr) -> MockServer {
    let dir_srv = MockServer::start().await;
    let body = serde_json::json!({
        "response": {
            "servers": [{
                "type": "CDN",
                "host": cdn_addr.to_string(),
                "vhost": cdn_addr.to_string(),
                "https_support": "optional",
                "weighted_load": 1.0
            }]
        }
    });
    Mock::given(method("GET"))
        .and(path("/dir"))
        .respond_with(ResponseTemplate::new(200).set_body_json(body))
        .mount(&dir_srv)
        .await;
    dir_srv
}

#[tokio::test(flavor = "multi_thread")]
async fn lancache_no_cache_preserves_cell_and_routes_through_directory() {
    use wiremock::matchers::query_param;
    let (manifest_bytes, wires, expected) = build_fixture();
    let cdn = MockServer::start().await;
    mount_chunks(&cdn, &wires).await;

    let dir_srv = MockServer::start().await;
    let body = serde_json::json!({
        "response": {
            "servers": [{
                "type": "CDN",
                "host": cdn.address().to_string(),
                "vhost": cdn.address().to_string(),
                "https_support": "optional",
                "weighted_load": 1.0
            }]
        }
    });
    Mock::given(method("GET"))
        .and(path("/dir"))
        .and(query_param("cell_id", "141"))
        .respond_with(ResponseTemplate::new(200).set_body_json(body))
        .expect(1)
        .mount(&dir_srv)
        .await;

    let tmp = tempfile::tempdir().unwrap();
    let manifest_path = tmp.path().join("731.manifest");
    std::fs::write(&manifest_path, &manifest_bytes).unwrap();
    let out = tmp.path().join("out");

    let mut req = JobRequest::new(480, out.clone());
    req.depots = vec![DepotSpec {
        depot_id: DEPOT_ID,
        manifest_id: MANIFEST_GID,
        manifest_path,
        key_hex: hex(&KEY),
    }];
    req.servers = ServerSource::Lancache;
    req.fallback_cell_id = 141;
    req.dir_cache_path = Some(tmp.path().join("dir_cache.json"));
    req.lancache_override = Some(None);
    req.directory_url_override = Some(format!("http://{}/dir", dir_srv.address()));

    let (tx, drain) = drain_events();
    let report = omega_factor::run_job(req, Control::new(2), tx)
        .await
        .unwrap();
    let events = drain.await.unwrap();
    assert!(report.wire_bytes > 0, "report={report:?} events={events:?}");
    for (name, bytes) in expected {
        assert_eq!(std::fs::read(out.join(name)).unwrap(), bytes);
    }
    assert!(events.iter().any(|ev| matches!(
        ev,
        OmegaEvent::RouteResolved {
            requested_route: "lancache",
            effective_route: "directory",
            requested_cell_id: 141,
            lancache_detected: Some(false),
            fallback_occurred: true,
            fallback_reason: Some("no_cache"),
            auth_needed: false,
            ..
        }
    )));
    assert!(events.iter().any(|ev| matches!(
        ev,
        OmegaEvent::JobFinished {
            requested_route: "lancache",
            effective_route: Some("directory"),
            requested_cell_id: 141,
            lancache_detected: Some(false),
            fallback_occurred: true,
            fallback_reason: Some("no_cache"),
            auth_needed: false,
            ..
        }
    )));
}

#[tokio::test(flavor = "multi_thread")]
async fn lancache_no_cache_with_token_gated_public_cdn_mints_and_tracks_auth() {
    use wiremock::matchers::query_param;
    let (manifest_bytes, wires, expected) = build_fixture();
    let cdn = MockServer::start().await;
    for (id, wire) in &wires {
        let hex_id = id.to_string();
        Mock::given(method("GET"))
            .and(path(format!("/depot/{DEPOT_ID}/chunk/{hex_id}")))
            .and(query_param("__token__", "tok-lan-fallback"))
            .respond_with(ResponseTemplate::new(200).set_body_bytes(wire.clone()))
            .mount(&cdn)
            .await;
    }
    Mock::given(method("GET"))
        .and(path_regex(format!("/depot/{DEPOT_ID}/chunk/.*")))
        .respond_with(ResponseTemplate::new(403))
        .with_priority(10)
        .mount(&cdn)
        .await;

    let dir_srv = mock_directory_server(*cdn.address()).await;
    struct FixedBroker;
    impl omega_factor::TokenBroker for FixedBroker {
        fn get_token(
            &self,
            _app_id: u32,
            _depot_id: u32,
            _host: &str,
        ) -> omega_factor::session::TokenFuture<'_> {
            Box::pin(async move { Ok(Some("?__token__=tok-lan-fallback".to_owned())) })
        }
    }

    let tmp = tempfile::tempdir().unwrap();
    let manifest_path = tmp.path().join("731.manifest");
    std::fs::write(&manifest_path, &manifest_bytes).unwrap();
    let out = tmp.path().join("out");

    let mut req = JobRequest::new(480, out.clone());
    req.depots = vec![DepotSpec {
        depot_id: DEPOT_ID,
        manifest_id: MANIFEST_GID,
        manifest_path,
        key_hex: hex(&KEY),
    }];
    req.servers = ServerSource::Lancache;
    req.fallback_cell_id = 141;
    req.dir_cache_path = Some(tmp.path().join("dir_cache.json"));
    req.lancache_override = Some(None);
    req.directory_url_override = Some(format!("http://{}/dir", dir_srv.address()));
    req.token_broker = Some(std::sync::Arc::new(FixedBroker));

    let (tx, drain) = drain_events();
    let _report = omega_factor::run_job(req, Control::new(2), tx)
        .await
        .unwrap();
    let events = drain.await.unwrap();
    for (name, bytes) in expected {
        assert_eq!(std::fs::read(out.join(name)).unwrap(), bytes);
    }
    assert!(events.iter().any(|ev| matches!(
        ev,
        OmegaEvent::JobFinished {
            effective_route: Some("directory"),
            auth_needed: true,
            fallback_occurred: true,
            ..
        }
    )));
}

#[tokio::test(flavor = "multi_thread")]
async fn lancache_healthy_cache_uses_cache_without_public_directory() {
    let (manifest_bytes, wires, expected) = build_fixture();
    let cache = MockServer::start().await;
    mount_chunks(&cache, &wires).await;

    let dir_srv = MockServer::start().await;
    Mock::given(method("GET"))
        .respond_with(ResponseTemplate::new(500))
        .expect(0)
        .mount(&dir_srv)
        .await;

    let tmp = tempfile::tempdir().unwrap();
    let manifest_path = tmp.path().join("731.manifest");
    std::fs::write(&manifest_path, &manifest_bytes).unwrap();
    let out = tmp.path().join("out");

    let mut req = JobRequest::new(480, out.clone());
    req.depots = vec![DepotSpec {
        depot_id: DEPOT_ID,
        manifest_id: MANIFEST_GID,
        manifest_path,
        key_hex: hex(&KEY),
    }];
    req.servers = ServerSource::Lancache;
    req.fallback_cell_id = 141;
    req.dir_cache_path = Some(tmp.path().join("dir_cache.json"));
    req.lancache_override = Some(Some(
        Server::parse_explicit(&format!("http://{}", cache.address())).unwrap(),
    ));
    req.directory_url_override = Some(format!("http://{}/dir", dir_srv.address()));

    let (tx, drain) = drain_events();
    let report = omega_factor::run_job(req, Control::new(2), tx)
        .await
        .unwrap();
    let events = drain.await.unwrap();
    assert!(report.wire_bytes > 0, "report={report:?} events={events:?}");
    for (name, bytes) in expected {
        assert_eq!(std::fs::read(out.join(name)).unwrap(), bytes);
    }
    assert!(events.iter().any(|ev| matches!(
        ev,
        OmegaEvent::JobFinished {
            requested_route: "lancache",
            effective_route: Some("lancache"),
            lancache_detected: Some(true),
            fallback_occurred: false,
            fallback_reason: None,
            auth_needed: false,
            ..
        }
    )));
}

#[tokio::test(flavor = "multi_thread")]
async fn lancache_broken_cache_falls_back_once_preserves_speed_limit_and_wire_bytes() {
    use wiremock::matchers::query_param;
    // 8 separate chunks downloaded concurrently against a broken 503 cache:
    // fallback must resolve directory at most once and preserve the cell + speed cap.
    let mut files = Vec::new();
    let mut wires = Vec::new();
    let mut expected = Vec::new();
    for i in 0..8u8 {
        let content = pattern(10 + i, 40_000);
        let (id, wire) = make_wire_chunk(&content);
        let adler = SteamAdler32::compute(&content).0;
        let name = format!("part_{i}.bin");
        expected.push((name.clone(), content.clone()));
        wires.push((id, wire));
        files.push(TestFile {
            name,
            content,
            chunks: vec![(id, adler, 40_000, 0)],
        });
    }
    let manifest_bytes = serialize_manifest(&files);

    let broken_cache = MockServer::start().await;
    Mock::given(method("GET"))
        .respond_with(ResponseTemplate::new(503))
        .mount(&broken_cache)
        .await;

    let public_cdn = MockServer::start().await;
    mount_chunks(&public_cdn, &wires).await;

    let dir_srv = MockServer::start().await;
    let body = serde_json::json!({
        "response": {
            "servers": [{
                "type": "CDN",
                "host": public_cdn.address().to_string(),
                "vhost": public_cdn.address().to_string(),
                "https_support": "optional",
                "weighted_load": 1.0
            }]
        }
    });
    Mock::given(method("GET"))
        .and(path("/dir"))
        .and(query_param("cell_id", "141"))
        .respond_with(ResponseTemplate::new(200).set_body_json(body))
        .expect(1)
        .mount(&dir_srv)
        .await;

    let tmp = tempfile::tempdir().unwrap();
    let manifest_path = tmp.path().join("731.manifest");
    std::fs::write(&manifest_path, &manifest_bytes).unwrap();
    let out = tmp.path().join("out");

    let mut req = JobRequest::new(480, out.clone());
    req.depots = vec![DepotSpec {
        depot_id: DEPOT_ID,
        manifest_id: MANIFEST_GID,
        manifest_path,
        key_hex: hex(&KEY),
    }];
    req.servers = ServerSource::Lancache;
    req.fallback_cell_id = 141;
    req.speed_limit_bps = Some(1_048_576);
    req.max_concurrency = 8;
    req.dir_cache_path = Some(tmp.path().join("dir_cache.json"));
    req.lancache_override = Some(Some(
        Server::parse_explicit(&format!("http://{}", broken_cache.address())).unwrap(),
    ));
    req.directory_url_override = Some(format!("http://{}/dir", dir_srv.address()));

    let (tx, drain) = drain_events();
    let report = omega_factor::run_job(req, Control::new(8), tx)
        .await
        .unwrap();
    let events = drain.await.unwrap();
    assert!(report.wire_bytes > 0, "report={report:?} events={events:?}");
    for (name, bytes) in expected {
        assert_eq!(std::fs::read(out.join(name)).unwrap(), bytes);
    }
    assert!(events.iter().any(|ev| matches!(
        ev,
        OmegaEvent::JobFinished {
            requested_route: "lancache",
            effective_route: Some("directory"),
            requested_cell_id: 141,
            lancache_detected: Some(true),
            fallback_occurred: true,
            fallback_reason: Some("http_unavailable"),
            ..
        }
    )));
    assert_eq!(
        report.retries as usize,
        broken_cache.received_requests().await.unwrap().len()
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn lancache_wrong_key_against_healthy_cache_does_not_fallback() {
    let (manifest_bytes, wires, _) = build_fixture();
    let cache = MockServer::start().await;
    mount_chunks(&cache, &wires).await;

    let dir_srv = MockServer::start().await;
    Mock::given(method("GET"))
        .respond_with(ResponseTemplate::new(200))
        .expect(0)
        .mount(&dir_srv)
        .await;

    let tmp = tempfile::tempdir().unwrap();
    let manifest_path = tmp.path().join("731.manifest");
    std::fs::write(&manifest_path, &manifest_bytes).unwrap();
    let out = tmp.path().join("out");

    let mut req = JobRequest::new(480, out);
    req.depots = vec![DepotSpec {
        depot_id: DEPOT_ID,
        manifest_id: MANIFEST_GID,
        manifest_path,
        key_hex: "11".repeat(32),
    }];
    req.servers = ServerSource::Lancache;
    req.lancache_override = Some(Some(
        Server::parse_explicit(&format!("http://{}", cache.address())).unwrap(),
    ));
    req.directory_url_override = Some(format!("http://{}/dir", dir_srv.address()));

    let (tx, _drain) = drain_events();
    let report = omega_factor::run_job(req, Control::new(2), tx)
        .await
        .unwrap();
    assert!(!report.depots[0].ok, "wrong key must fail depot");
    let msg = report.depots[0].message.to_lowercase();
    assert!(
        msg.contains("decrypt") || msg.contains("chunk") || msg.contains("padding"),
        "expected decrypt failure without directory fallback, got {msg}"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn explicit_broken_server_never_falls_back_to_directory() {
    let (manifest_bytes, _, _) = build_fixture();
    let broken = MockServer::start().await;
    Mock::given(method("GET"))
        .respond_with(ResponseTemplate::new(503).insert_header("Retry-After", "0"))
        .expect(1..)
        .mount(&broken)
        .await;

    let dir_srv = MockServer::start().await;
    Mock::given(method("GET"))
        .respond_with(ResponseTemplate::new(200))
        .expect(0)
        .mount(&dir_srv)
        .await;

    let tmp = tempfile::tempdir().unwrap();
    let manifest_path = tmp.path().join("731.manifest");
    std::fs::write(&manifest_path, &manifest_bytes).unwrap();
    let out = tmp.path().join("out");

    let mut req = JobRequest::new(480, out);
    req.depots = vec![DepotSpec {
        depot_id: DEPOT_ID,
        manifest_id: MANIFEST_GID,
        manifest_path,
        key_hex: hex(&KEY),
    }];
    req.servers = ServerSource::Explicit(vec![Server::parse_explicit(&format!(
        "http://{}",
        broken.address()
    ))
    .unwrap()]);
    req.directory_url_override = Some(format!("http://{}/dir", dir_srv.address()));

    let (tx, _drain) = drain_events();
    let report = omega_factor::run_job(req, Control::new(2), tx)
        .await
        .unwrap();
    assert!(
        !report.depots[0].ok,
        "explicit broken server must fail without directory fallback: {report:?}"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn local_only_verify_with_lancache_makes_zero_network_calls_and_reports_no_effective_route() {
    let (manifest_bytes, wires, _) = build_fixture();
    let cache = MockServer::start().await;
    mount_chunks(&cache, &wires).await;

    let tmp = tempfile::tempdir().unwrap();
    let manifest_path = tmp.path().join("731.manifest");
    std::fs::write(&manifest_path, &manifest_bytes).unwrap();
    let out = tmp.path().join("out");

    let mut initial = JobRequest::new(480, out.clone());
    initial.depots = vec![DepotSpec {
        depot_id: DEPOT_ID,
        manifest_id: MANIFEST_GID,
        manifest_path: manifest_path.clone(),
        key_hex: hex(&KEY),
    }];
    initial.servers = ServerSource::Explicit(vec![Server::parse_explicit(&format!(
        "http://{}",
        cache.address()
    ))
    .unwrap()]);
    let (tx0, _d0) = drain_events();
    omega_factor::run_job(initial, Control::new(2), tx0)
        .await
        .unwrap();

    // Now verify with Lancache configured against servers that expect 0 hits.
    let unused_cache = MockServer::start().await;
    Mock::given(method("GET"))
        .respond_with(ResponseTemplate::new(503))
        .expect(0)
        .mount(&unused_cache)
        .await;
    let unused_dir = MockServer::start().await;
    Mock::given(method("GET"))
        .respond_with(ResponseTemplate::new(500))
        .expect(0)
        .mount(&unused_dir)
        .await;

    let mut verify_req = JobRequest::new(480, out);
    verify_req.depots = vec![DepotSpec {
        depot_id: DEPOT_ID,
        manifest_id: MANIFEST_GID,
        manifest_path,
        key_hex: hex(&KEY),
    }];
    verify_req.verify = true;
    verify_req.servers = ServerSource::Lancache;
    verify_req.dir_cache_path = Some(tmp.path().join("dir_cache.json"));
    verify_req.lancache_override = Some(Some(
        Server::parse_explicit(&format!("http://{}", unused_cache.address())).unwrap(),
    ));
    verify_req.directory_url_override = Some(format!("http://{}/dir", unused_dir.address()));

    let (tx, drain) = drain_events();
    let report = omega_factor::run_job(verify_req, Control::new(2), tx)
        .await
        .unwrap();
    let events = drain.await.unwrap();
    assert_eq!(report.wire_bytes, 0);
    assert!(
        !events
            .iter()
            .any(|ev| matches!(ev, OmegaEvent::RouteResolved { .. })),
        "local-only verify must not emit RouteResolved"
    );
    assert!(events.iter().any(|ev| matches!(
        ev,
        OmegaEvent::JobFinished {
            requested_route: "lancache",
            effective_route: None,
            lancache_detected: None,
            fallback_occurred: false,
            fallback_reason: None,
            auth_needed: false,
            ..
        }
    )));
}

#[tokio::test(flavor = "multi_thread")]
async fn run_job_recovers_from_transient_broker_error_within_same_job() {
    use std::sync::atomic::{AtomicUsize, Ordering};
    use std::sync::Arc;
    use wiremock::matchers::query_param;

    let (manifest_bytes, wires, expected) = build_fixture();
    let cdn = MockServer::start().await;
    for (id, wire) in &wires {
        let hex_id = id.to_string();
        Mock::given(method("GET"))
            .and(path(format!("/depot/{DEPOT_ID}/chunk/{hex_id}")))
            .and(query_param("__token__", "recovered-tok"))
            .respond_with(ResponseTemplate::new(200).set_body_bytes(wire.clone()))
            .mount(&cdn)
            .await;
    }
    Mock::given(method("GET"))
        .and(path_regex(format!("/depot/{DEPOT_ID}/chunk/.*")))
        .respond_with(ResponseTemplate::new(403))
        .with_priority(10)
        .mount(&cdn)
        .await;

    struct FailFirstBroker(AtomicUsize);
    impl omega_factor::TokenBroker for FailFirstBroker {
        fn get_token(
            &self,
            _app_id: u32,
            _depot_id: u32,
            _host: &str,
        ) -> omega_factor::session::TokenFuture<'_> {
            let n = self.0.fetch_add(1, Ordering::SeqCst);
            Box::pin(async move {
                if n == 0 {
                    Err("Busy".to_owned())
                } else {
                    Ok(Some("?__token__=recovered-tok".to_owned()))
                }
            })
        }
    }

    let tmp = tempfile::tempdir().unwrap();
    let manifest_path = tmp.path().join("731.manifest");
    std::fs::write(&manifest_path, &manifest_bytes).unwrap();
    let out = tmp.path().join("out");

    let dir_srv = mock_directory_server(*cdn.address()).await;
    let broker = Arc::new(FailFirstBroker(AtomicUsize::new(0)));
    let mut req = JobRequest::new(480, out.clone());
    req.depots = vec![DepotSpec {
        depot_id: DEPOT_ID,
        manifest_id: MANIFEST_GID,
        manifest_path,
        key_hex: hex(&KEY),
    }];
    req.servers = ServerSource::Directory { cell_id: 1 };
    req.dir_cache_path = Some(tmp.path().join("dir_cache.json"));
    req.directory_url_override = Some(format!("http://{}/dir", dir_srv.address()));
    req.token_broker = Some(broker.clone());

    let (tx, drain) = drain_events();
    let report = omega_factor::run_job(req, Control::new(2), tx)
        .await
        .unwrap();
    let events = drain.await.unwrap();
    assert!(report.wire_bytes > 0, "report={report:?} events={events:?}");
    for (name, bytes) in expected {
        assert_eq!(std::fs::read(out.join(name)).unwrap(), bytes);
    }
    assert!(broker.0.load(Ordering::SeqCst) >= 2);
    assert!(events.iter().any(|ev| matches!(
        ev,
        OmegaEvent::JobFinished {
            auth_needed: true,
            ..
        }
    )));
}

#[tokio::test(flavor = "multi_thread")]
async fn cli_resume_lancache_under_proxy_converts_to_directory_with_saved_cell() {
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    let (manifest_bytes, _, _) = build_fixture();
    let tmp = tempfile::tempdir().unwrap();
    let manifest_path = tmp.path().join("731.manifest");
    std::fs::write(&manifest_path, &manifest_bytes).unwrap();
    let out = tmp.path().join("out");
    std::fs::create_dir_all(&out).unwrap();

    let mut seed = JobRequest::new(480, out.clone());
    seed.depots = vec![DepotSpec {
        depot_id: DEPOT_ID,
        manifest_id: MANIFEST_GID,
        manifest_path,
        key_hex: hex(&KEY),
    }];
    seed.servers = ServerSource::Lancache;
    seed.fallback_cell_id = 141;
    omega_factor::save_job_spec(&out, &seed, "running", Some("lan-proxy-1".into())).unwrap();

    // Minimal proxy trap: records first CONNECT/HTTP request line so we prove
    // it targets api.steampowered.com over the proxy (never local DNS/lancache),
    // then closes cleanly with 502 so the job exits quickly without live network.
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let proxy_addr = listener.local_addr().unwrap();
    let saw_steam_dir = std::sync::Arc::new(std::sync::atomic::AtomicBool::new(false));
    let saw_flag = saw_steam_dir.clone();
    let accept_task = tokio::spawn(async move {
        while let Ok((mut sock, _)) = listener.accept().await {
            let f = saw_flag.clone();
            tokio::spawn(async move {
                let mut buf = [0u8; 1024];
                if let Ok(n) = sock.read(&mut buf).await {
                    let req = String::from_utf8_lossy(&buf[..n]);
                    if req.contains("api.steampowered.com") {
                        f.store(true, std::sync::atomic::Ordering::SeqCst);
                    }
                }
                let _ = sock
                    .write_all(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n")
                    .await;
            });
        }
    });

    let out_str = out.to_str().unwrap().to_owned();
    let key_str = hex(&KEY);
    let proxy_url = format!("http://{proxy_addr}");
    let res = tokio::task::spawn_blocking(move || {
        run_worker_args(&[
            "resume".into(),
            "--machine".into(),
            "-dir".into(),
            out_str,
            "-depotkey".into(),
            key_str,
            "-proxy".into(),
            proxy_url,
            "--ignore-stdin-eof".into(),
        ])
    })
    .await
    .unwrap();
    accept_task.abort();

    let stdout = String::from_utf8_lossy(&res.stdout);
    let stderr = String::from_utf8_lossy(&res.stderr);
    assert!(
        stderr.contains("-use-lancache ignored because -proxy is set"),
        "expected warning in stderr: {stderr}"
    );
    assert!(
        stdout.contains("\"server_source\":\"directory\"")
            && stdout.contains("\"requested_cell_id\":141"),
        "resumed JobStarted must convert Lancache->Directory preserving cell 141: {stdout}"
    );
    assert!(
        saw_steam_dir.load(std::sync::atomic::Ordering::SeqCst),
        "expected proxied directory traffic to hit proxy trap"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn job_plan_cross_depot_ownership_and_accurate_verify_bytes() {
    let f_a = pattern(11, 24_576);
    let f_shared = pattern(22, 16_384);
    let (id_a, w_a) = make_wire_chunk(&f_a);
    let (id_s, w_s) = make_wire_chunk(&f_shared);

    let m_a = serialize_manifest_for(
        &[
            TestFile {
                name: "a_only.bin".into(),
                content: f_a.clone(),
                chunks: vec![(id_a, SteamAdler32::compute(&f_a).0, f_a.len() as u32, 0)],
            },
            TestFile {
                name: "shared.bin".into(),
                content: f_shared.clone(),
                chunks: vec![(
                    id_s,
                    SteamAdler32::compute(&f_shared).0,
                    f_shared.len() as u32,
                    0,
                )],
            },
        ],
        DEPOT_ID,
        MANIFEST_GID,
    );
    let m_b = serialize_manifest_for(
        &[TestFile {
            name: "shared.bin".into(),
            content: f_shared.clone(),
            chunks: vec![(
                id_s,
                SteamAdler32::compute(&f_shared).0,
                f_shared.len() as u32,
                0,
            )],
        }],
        732,
        424243,
    );

    let cdn = MockServer::start().await;
    for (did, cid, wire) in [(DEPOT_ID, &id_a, &w_a), (732, &id_s, &w_s)] {
        Mock::given(method("GET"))
            .and(path(format!("/depot/{did}/chunk/{cid}")))
            .respond_with(ResponseTemplate::new(200).set_body_bytes(wire.clone()))
            .mount(&cdn)
            .await;
    }

    let tmp = tempfile::tempdir().unwrap();
    let p_a = tmp.path().join("731.manifest");
    let p_b = tmp.path().join("732.manifest");
    std::fs::write(&p_a, &m_a).unwrap();
    std::fs::write(&p_b, &m_b).unwrap();
    let out = tmp.path().join("out");

    // 1. Fresh multi-depot install with overlap: JobPlan counts each owned file once,
    //    and missing destinations contribute 0 initial verify bytes (1x total).
    let make_req = |verify: bool| {
        let mut req = JobRequest::new(480, out.clone());
        req.depots = vec![
            DepotSpec {
                depot_id: DEPOT_ID,
                manifest_id: MANIFEST_GID,
                manifest_path: p_a.clone(),
                key_hex: hex(&KEY),
            },
            DepotSpec {
                depot_id: 732,
                manifest_id: 424243,
                manifest_path: p_b.clone(),
                key_hex: hex(&KEY),
            },
        ];
        req.verify = verify;
        req.servers = ServerSource::Explicit(vec![Server::parse_explicit(&format!(
            "http://{}",
            cdn.address()
        ))
        .unwrap()]);
        req
    };

    let expected_total = (f_a.len() + f_shared.len()) as u64;
    let (tx1, d1) = drain_events();
    let rep1 = omega_factor::run_job(make_req(false), Control::new(2), tx1)
        .await
        .unwrap();
    assert!(rep1.success());
    let ev1 = d1.await.unwrap();
    assert!(ev1.iter().any(|e| matches!(
        e,
        OmegaEvent::JobPlan {
            depots: 2,
            total_bytes,
            total_files: 2,
            total_compressed_bytes,
        } if *total_bytes == expected_total && *total_compressed_bytes == expected_total
    )));
    assert!(ev1.iter().any(|e| matches!(
        e,
        OmegaEvent::JobFinished { verified_bytes, .. } if *verified_bytes == expected_total
    )));

    // 2. Stat-hint clean rerun hashes 0 bytes.
    let (tx2, d2) = drain_events();
    let rep2 = omega_factor::run_job(make_req(false), Control::new(2), tx2)
        .await
        .unwrap();
    assert!(rep2.success());
    let ev2 = d2.await.unwrap();
    assert!(ev2.iter().any(|e| matches!(
        e,
        OmegaEvent::JobFinished {
            verified_bytes: 0,
            wire_bytes: 0,
            ..
        }
    )));

    // 3. Tamper one file + verify=true: probe hashes full content (1x),
    //    repair + post-write verify hashes it again (2x) while intact sibling is 1x.
    std::fs::write(out.join("a_only.bin"), vec![0xAA; f_a.len()]).unwrap();
    let (tx3, d3) = drain_events();
    let rep3 = omega_factor::run_job(make_req(true), Control::new(2), tx3)
        .await
        .unwrap();
    assert!(rep3.success());
    let ev3 = d3.await.unwrap();
    let expected_ver3 = (f_a.len() * 2 + f_shared.len()) as u64;
    assert!(ev3.iter().any(|e| matches!(
        e,
        OmegaEvent::JobFinished { verified_bytes, .. } if *verified_bytes == expected_ver3
    )));
}

#[tokio::test(flavor = "multi_thread")]
async fn slow_in_flight_chunk_emits_wire_progress_before_completion() {
    use tokio::io::{AsyncReadExt, AsyncWriteExt};

    let mut state = 0x1234_5678u32;
    let content: Vec<u8> = (0..64 * 1024)
        .map(|_| {
            state ^= state << 13;
            state ^= state >> 17;
            state ^= state << 5;
            (state & 0xFF) as u8
        })
        .collect();
    let (cid, wire) = make_wire_chunk(&content);
    let split = wire.len() / 2;
    assert!(split > 0);
    let manifest = serialize_manifest(&[TestFile {
        name: "slow.bin".into(),
        content: content.clone(),
        chunks: vec![(
            cid,
            SteamAdler32::compute(&content).0,
            content.len() as u32,
            0,
        )],
    }]);

    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let wire_srv = wire.clone();
    let srv_task = tokio::spawn(async move {
        if let Ok((mut sock, _)) = listener.accept().await {
            let mut req_buf = [0u8; 1024];
            let _ = sock.read(&mut req_buf).await;
            let hdr = format!(
                "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                wire_srv.len()
            );
            sock.write_all(hdr.as_bytes()).await.unwrap();
            sock.write_all(&wire_srv[..split]).await.unwrap();
            sock.flush().await.unwrap();
            tokio::time::sleep(std::time::Duration::from_millis(650)).await;
            sock.write_all(&wire_srv[split..]).await.unwrap();
            sock.flush().await.unwrap();
        }
    });

    let tmp = tempfile::tempdir().unwrap();
    let mp = tmp.path().join("731.manifest");
    std::fs::write(&mp, &manifest).unwrap();
    let out = tmp.path().join("out");

    let mut req = JobRequest::new(480, out.clone());
    req.depots = vec![DepotSpec {
        depot_id: DEPOT_ID,
        manifest_id: MANIFEST_GID,
        manifest_path: mp,
        key_hex: hex(&KEY),
    }];
    req.servers = ServerSource::Explicit(vec![
        Server::parse_explicit(&format!("http://{addr}")).unwrap()
    ]);

    let (tx, drain) = drain_events();
    let rep = omega_factor::run_job(req, Control::new(1), tx)
        .await
        .unwrap();
    srv_task.abort();
    assert!(rep.success());
    assert_eq!(std::fs::read(out.join("slow.bin")).unwrap(), content);

    let events = drain.await.unwrap();
    let first_wire_idx = events.iter().position(
        |e| matches!(e, OmegaEvent::WireProgress { wire_bytes_total } if (1..=split as u64).contains(wire_bytes_total)),
    );
    let chunk_done_idx = events
        .iter()
        .position(|e| matches!(e, OmegaEvent::ChunkCompleted { .. }));
    assert!(
        first_wire_idx.is_some() && first_wire_idx < chunk_done_idx,
        "expected WireProgress before ChunkCompleted: wire={first_wire_idx:?} chunk={chunk_done_idx:?}"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn verify_low_space_passes_intact_and_preserves_existing_when_repair_exceeds_free() {
    let (manifest_bytes, wires, expected) = build_fixture();
    let cdn = MockServer::start().await;
    mount_chunks(&cdn, &wires).await;

    let tmp = tempfile::tempdir().unwrap();
    let mp = tmp.path().join("731.manifest");
    std::fs::write(&mp, &manifest_bytes).unwrap();
    let out = tmp.path().join("out");

    let mk_req = |verify: bool, avail: Option<u64>| {
        let mut req = JobRequest::new(480, out.clone());
        req.depots = vec![DepotSpec {
            depot_id: DEPOT_ID,
            manifest_id: MANIFEST_GID,
            manifest_path: mp.clone(),
            key_hex: hex(&KEY),
        }];
        req.verify = verify;
        req.available_space_override = avail;
        req.servers = ServerSource::Explicit(vec![Server::parse_explicit(&format!(
            "http://{}",
            cdn.address()
        ))
        .unwrap()]);
        req
    };

    // 1. Fresh install succeeds cleanly.
    let (tx0, _d0) = drain_events();
    assert!(
        omega_factor::run_job(mk_req(false, None), Control::new(2), tx0)
            .await
            .unwrap()
            .success()
    );

    // 2. Intact verify succeeds even with very low free space (100 B).
    let (tx1, _d1) = drain_events();
    let rep_ok = omega_factor::run_job(mk_req(true, Some(100)), Control::new(2), tx1)
        .await
        .unwrap();
    assert!(rep_ok.success());
    assert_eq!(rep_ok.wire_bytes, 0);

    // Enough space for the damaged 30,001-byte chunk, but not the 70,001-byte replacement.
    let no_cdn = MockServer::start().await;
    Mock::given(method("GET"))
        .respond_with(ResponseTemplate::new(200))
        .expect(0)
        .mount(&no_cdn)
        .await;
    let mut damaged = expected[0].1.clone();
    damaged[40_000] ^= 1;
    std::fs::write(out.join("hello.txt"), &damaged).unwrap();

    let mut repair_req = mk_req(true, Some(40_000));
    repair_req.servers = ServerSource::Explicit(vec![Server::parse_explicit(&format!(
        "http://{}",
        no_cdn.address()
    ))
    .unwrap()]);
    let (tx2, _d2) = drain_events();
    let rep_fail = omega_factor::run_job(repair_req, Control::new(2), tx2)
        .await
        .unwrap();
    assert!(!rep_fail.depots[0].ok);
    assert!(
        rep_fail.depots[0]
            .message
            .contains("insufficient disk space"),
        "expected space diagnostic, got: {}",
        rep_fail.depots[0].message
    );
    assert_eq!(std::fs::read(out.join("hello.txt")).unwrap(), damaged);
    assert_eq!(std::fs::read(out.join("data.bin")).unwrap(), expected[1].1);
    let part = out.join(format!(".omega/staging/{DEPOT_ID}/0.part"));
    assert!(!part.exists());

    // A failed retry must not discard an existing partial download.
    std::fs::write(&part, b"partial").unwrap();
    let (tx, _drain) = drain_events();
    let retry = omega_factor::run_job(mk_req(true, Some(100)), Control::new(2), tx)
        .await
        .unwrap();
    assert!(retry.depots[0].message.contains("insufficient disk space"));
    assert_eq!(std::fs::read(part).unwrap(), b"partial");
}

#[tokio::test(flavor = "multi_thread")]
async fn multi_depot_shares_global_active_file_budget_and_releases_on_error() {
    use std::sync::atomic::{AtomicUsize, Ordering};
    use std::sync::Arc;

    let build_depot = |depot_id: u32, gid: u64, count: usize, seed: u8| {
        let mut files = Vec::new();
        let mut wires = std::collections::HashMap::new();
        for i in 0..count {
            let content = vec![seed.wrapping_add(i as u8); 128];
            let (cid, wire) = make_wire_chunk(&content);
            wires.insert(cid.to_string(), wire);
            files.push(TestFile {
                name: format!("d{depot_id}/f{i:02}.bin"),
                content: content.clone(),
                chunks: vec![(cid, SteamAdler32::compute(&content).0, 128, 0)],
            });
        }
        (serialize_manifest_for(&files, depot_id, gid), wires)
    };

    let (m1, w1) = build_depot(731, 424242, 24, 10);
    let (m2, w2) = build_depot(732, 424243, 24, 90);
    let mut all_wires = w1;
    all_wires.extend(w2);
    let wires_arc = Arc::new(all_wires);

    let active_reqs = Arc::new(AtomicUsize::new(0));
    let max_reqs = Arc::new(AtomicUsize::new(0));
    let mut srv_tasks = Vec::new();
    let mut servers = Vec::new();
    for _ in 0..4 {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        servers.push(Server::parse_explicit(&format!("http://{addr}")).unwrap());
        let wires_srv = wires_arc.clone();
        let active_srv = active_reqs.clone();
        let max_srv = max_reqs.clone();
        srv_tasks.push(tokio::spawn(async move {
            use tokio::io::{AsyncReadExt, AsyncWriteExt};
            loop {
                let Ok((mut sock, _)) = listener.accept().await else {
                    break;
                };
                let wires_conn = wires_srv.clone();
                let active_c = active_srv.clone();
                let max_c = max_srv.clone();
                tokio::spawn(async move {
                    struct Guard(Arc<AtomicUsize>);
                    impl Drop for Guard {
                        fn drop(&mut self) {
                            self.0.fetch_sub(1, Ordering::SeqCst);
                        }
                    }
                    let mut buf = [0u8; 1024];
                    while let Ok(n) = sock.read(&mut buf).await {
                        if n == 0 {
                            break;
                        }
                        let cur = active_c.fetch_add(1, Ordering::SeqCst) + 1;
                        max_c.fetch_max(cur, Ordering::SeqCst);
                        let _guard = Guard(active_c.clone());
                        let req_str = String::from_utf8_lossy(&buf[..n]);
                        let path_part = req_str
                            .lines()
                            .next()
                            .and_then(|l| l.split_whitespace().nth(1))
                            .unwrap_or("");
                        let chunk = path_part.rsplit('/').next().unwrap_or("");
                        tokio::time::sleep(std::time::Duration::from_millis(75)).await;
                        if let Some(body) = wires_conn.get(chunk) {
                            let hdr = format!(
                                "HTTP/1.1 200 OK\r\nContent-Length: {}\r\n\r\n",
                                body.len()
                            );
                            if sock.write_all(hdr.as_bytes()).await.is_err()
                                || sock.write_all(body).await.is_err()
                            {
                                break;
                            }
                        } else {
                            let _ = sock
                                .write_all(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
                                .await;
                        }
                    }
                });
            }
        }));
    }

    let tmp = tempfile::tempdir().unwrap();
    let p1 = tmp.path().join("731.manifest");
    let p2 = tmp.path().join("732.manifest");
    std::fs::write(&p1, &m1).unwrap();
    std::fs::write(&p2, &m2).unwrap();

    // 1. 48 files across 2 depots with network concurrency 64 must still be capped
    //    at the shared job-wide active-file limit of 32 while staying concurrent.
    let mut req = JobRequest::new(480, tmp.path().join("out1"));
    req.depots = vec![
        DepotSpec {
            depot_id: 731,
            manifest_id: 424242,
            manifest_path: p1.clone(),
            key_hex: hex(&KEY),
        },
        DepotSpec {
            depot_id: 732,
            manifest_id: 424243,
            manifest_path: p2.clone(),
            key_hex: hex(&KEY),
        },
    ];
    req.servers = ServerSource::Explicit(servers);
    let (tx, _d) = drain_events();
    let rep = omega_factor::run_job(req, Control::new(64), tx)
        .await
        .unwrap();
    for h in srv_tasks {
        h.abort();
    }
    assert!(rep.success());
    let observed_max = max_reqs.load(Ordering::SeqCst);
    assert!(
        observed_max > 1 && observed_max <= 32,
        "expected concurrent <= 32 active file transfers across both depots, got {observed_max}"
    );

    // 2. Failing depot cancels/errors 32 files and releases permits so sibling completes cleanly.
    let fail_cdn = MockServer::start().await;
    Mock::given(method("GET"))
        .and(path_regex(r"^/depot/731/chunk/.*$"))
        .respond_with(ResponseTemplate::new(404))
        .mount(&fail_cdn)
        .await;
    for (cid, wire) in build_depot(732, 424243, 24, 90).1 {
        Mock::given(method("GET"))
            .and(path(format!("/depot/732/chunk/{cid}")))
            .respond_with(
                ResponseTemplate::new(200)
                    .set_body_bytes(wire)
                    .set_delay(std::time::Duration::from_millis(30)),
            )
            .mount(&fail_cdn)
            .await;
    }
    let (m_big_err, _) = build_depot(731, 424242, 40, 10);
    std::fs::write(&p1, &m_big_err).unwrap();

    let mut req2 = JobRequest::new(480, tmp.path().join("out2"));
    req2.depots = vec![
        DepotSpec {
            depot_id: 731,
            manifest_id: 424242,
            manifest_path: p1,
            key_hex: hex(&KEY),
        },
        DepotSpec {
            depot_id: 732,
            manifest_id: 424243,
            manifest_path: p2,
            key_hex: hex(&KEY),
        },
    ];
    req2.servers = ServerSource::Explicit(vec![Server::parse_explicit(&format!(
        "http://{}",
        fail_cdn.address()
    ))
    .unwrap()]);
    let (tx2, _d2) = drain_events();
    let rep2 = omega_factor::run_job(req2, Control::new(64), tx2)
        .await
        .unwrap();
    assert!(!rep2.depots[0].ok);
    assert!(rep2.depots[1].ok);
    assert_eq!(rep2.depots[1].files_completed, 24);
}

#[tokio::test]
async fn payload_budget_bounds_inflight_chunks_and_completes_oversized_and_contention() {
    use std::sync::atomic::{AtomicUsize, Ordering};
    use std::sync::Arc;

    let mut files = Vec::new();
    let mut wires = std::collections::HashMap::new();
    for i in 0..12 {
        let content = vec![0x30u8.wrapping_add(i as u8); 1024];
        let (cid, wire) = make_wire_chunk(&content);
        wires.insert(cid.to_string(), wire);
        files.push(TestFile {
            name: format!("chunked/f{i:02}.bin"),
            content: content.clone(),
            chunks: vec![(cid, SteamAdler32::compute(&content).0, 1024, 0)],
        });
    }
    // Legal oversized chunk whose size (4096) exceeds the entire 2048-byte budget.
    let big_content = vec![0x7au8; 4096];
    let (big_cid, big_wire) = make_wire_chunk(&big_content);
    wires.insert(big_cid.to_string(), big_wire);
    files.push(TestFile {
        name: "chunked/oversized.bin".to_owned(),
        content: big_content.clone(),
        chunks: vec![(big_cid, SteamAdler32::compute(&big_content).0, 4096, 0)],
    });
    let manifest = serialize_manifest(&files);
    let wires_arc = Arc::new(wires);

    let active_reqs = Arc::new(AtomicUsize::new(0));
    let max_reqs = Arc::new(AtomicUsize::new(0));
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let wires_srv = wires_arc.clone();
    let active_srv = active_reqs.clone();
    let max_srv = max_reqs.clone();
    let srv_task = tokio::spawn(async move {
        use tokio::io::{AsyncReadExt, AsyncWriteExt};
        loop {
            let Ok((mut sock, _)) = listener.accept().await else {
                break;
            };
            let wires_conn = wires_srv.clone();
            let active_c = active_srv.clone();
            let max_c = max_srv.clone();
            tokio::spawn(async move {
                struct Guard(Arc<AtomicUsize>);
                impl Drop for Guard {
                    fn drop(&mut self) {
                        self.0.fetch_sub(1, Ordering::SeqCst);
                    }
                }
                let mut buf = [0u8; 1024];
                while let Ok(n) = sock.read(&mut buf).await {
                    if n == 0 {
                        break;
                    }
                    let cur = active_c.fetch_add(1, Ordering::SeqCst) + 1;
                    max_c.fetch_max(cur, Ordering::SeqCst);
                    let _guard = Guard(active_c.clone());
                    let req_str = String::from_utf8_lossy(&buf[..n]);
                    let path_part = req_str
                        .lines()
                        .next()
                        .and_then(|l| l.split_whitespace().nth(1))
                        .unwrap_or("");
                    let chunk = path_part.rsplit('/').next().unwrap_or("");
                    tokio::time::sleep(std::time::Duration::from_millis(45)).await;
                    if let Some(body) = wires_conn.get(chunk) {
                        let hdr =
                            format!("HTTP/1.1 200 OK\r\nContent-Length: {}\r\n\r\n", body.len());
                        if sock.write_all(hdr.as_bytes()).await.is_err()
                            || sock.write_all(body).await.is_err()
                        {
                            break;
                        }
                    } else {
                        let _ = sock
                            .write_all(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
                            .await;
                    }
                }
            });
        }
    });

    let tmp = tempfile::tempdir().unwrap();
    let mpath = tmp.path().join("731.manifest");
    std::fs::write(&mpath, &manifest).unwrap();
    let out_dir = tmp.path().join("out");

    // 13 concurrent files want to run with network concurrency 16, but the
    // 2048-byte budget permits at most 2 concurrent 1024-byte chunks (and runs
    // the 4096-byte oversized chunk cleanly via clamping without starving).
    let mut req = JobRequest::new(480, out_dir.clone());
    req.depots = vec![DepotSpec {
        depot_id: 731,
        manifest_id: 424242,
        manifest_path: mpath,
        key_hex: hex(&KEY),
    }];
    req.servers = ServerSource::Explicit(vec![
        Server::parse_explicit(&format!("http://{addr}")).unwrap()
    ]);
    req.payload_budget_bytes_override = Some(2048);

    let (tx, _d) = drain_events();
    let rep = omega_factor::run_job(req, Control::new(16), tx)
        .await
        .unwrap();
    srv_task.abort();
    assert!(rep.success());
    assert_eq!(rep.depots[0].files_completed, 13);
    assert_eq!(
        std::fs::read(out_dir.join("chunked/oversized.bin")).unwrap(),
        big_content
    );
    let observed_max = max_reqs.load(Ordering::SeqCst);
    assert!(
        observed_max > 1 && observed_max <= 2,
        "expected <= 2 concurrent chunks under 2048B budget despite concurrency=16, got {observed_max}"
    );
}

#[tokio::test]
async fn payload_budget_releases_on_error_so_sibling_completes() {
    let build_depot = |depot_id: u32, gid: u64, count: usize, seed: u8| {
        let mut files = Vec::new();
        let mut wires = std::collections::HashMap::new();
        for i in 0..count {
            let content = vec![seed.wrapping_add(i as u8); 1024];
            let (cid, wire) = make_wire_chunk(&content);
            wires.insert(cid.to_string(), wire);
            files.push(TestFile {
                name: format!("d{depot_id}/f{i:02}.bin"),
                content: content.clone(),
                chunks: vec![(cid, SteamAdler32::compute(&content).0, 1024, 0)],
            });
        }
        (serialize_manifest_for(&files, depot_id, gid), wires)
    };

    let (m1, _) = build_depot(731, 424242, 16, 1);
    let (m2, w2) = build_depot(732, 424243, 8, 50);

    let cdn = MockServer::start().await;
    Mock::given(method("GET"))
        .and(path_regex(r"^/depot/731/chunk/.*$"))
        .respond_with(ResponseTemplate::new(404))
        .mount(&cdn)
        .await;
    for (cid, wire) in w2 {
        Mock::given(method("GET"))
            .and(path(format!("/depot/732/chunk/{cid}")))
            .respond_with(
                ResponseTemplate::new(200)
                    .set_body_bytes(wire)
                    .set_delay(std::time::Duration::from_millis(25)),
            )
            .mount(&cdn)
            .await;
    }

    let tmp = tempfile::tempdir().unwrap();
    let p1 = tmp.path().join("731.manifest");
    let p2 = tmp.path().join("732.manifest");
    std::fs::write(&p1, &m1).unwrap();
    std::fs::write(&p2, &m2).unwrap();

    let mut req = JobRequest::new(480, tmp.path().join("out"));
    req.depots = vec![
        DepotSpec {
            depot_id: 731,
            manifest_id: 424242,
            manifest_path: p1,
            key_hex: hex(&KEY),
        },
        DepotSpec {
            depot_id: 732,
            manifest_id: 424243,
            manifest_path: p2,
            key_hex: hex(&KEY),
        },
    ];
    req.servers = ServerSource::Explicit(vec![Server::parse_explicit(&format!(
        "http://{}",
        cdn.address()
    ))
    .unwrap()]);
    req.payload_budget_bytes_override = Some(2048);

    let (tx, _d) = drain_events();
    let rep = omega_factor::run_job(req, Control::new(16), tx)
        .await
        .unwrap();
    assert!(!rep.depots[0].ok);
    assert!(rep.depots[1].ok);
    assert_eq!(rep.depots[1].files_completed, 8);
}

#[cfg(target_os = "linux")]
#[tokio::test]
async fn scattered_reuse_under_low_nofile_avoids_emfile_and_redownload() {
    use std::sync::atomic::{AtomicUsize, Ordering};
    use std::sync::Arc;

    // Install 350 small old files (gid 100), then update to gid 200 where 4 new
    // files reassemble all 350 chunks scattered across those 350 old files.
    // Under RLIMIT_NOFILE = 300 in an isolated child process, 100% of chunks are
    // reusable locally: zero HTTP requests and zero EMFILE failures should occur.
    let tmp = tempfile::tempdir().unwrap();
    let out = tmp.path().join("out");
    std::fs::create_dir_all(out.join(".DepotDownloader")).unwrap();

    let mut old_files = Vec::new();
    let mut new_chunks_per_file: [Vec<(ChunkId, u32, u32, u64)>; 4] = Default::default();
    let mut new_bytes_per_file: [Vec<u8>; 4] = Default::default();
    let mut old_offsets = [0u64; 4];

    for i in 0..350usize {
        let mut bytes = vec![0u8; 64];
        bytes[..8].copy_from_slice(&(i as u64).to_le_bytes());
        for (idx, b) in bytes[8..].iter_mut().enumerate() {
            *b = ((i * 31 + idx) & 0xff) as u8;
        }
        let sha1: [u8; 20] = Sha1::digest(&bytes).into();
        let cid = ChunkId(sha1);
        let adler = SteamAdler32::compute(&bytes).0;
        let rel = format!("old/s{i:03}.bin");
        let full = out.join(&rel);
        std::fs::create_dir_all(full.parent().unwrap()).unwrap();
        std::fs::write(&full, &bytes).unwrap();
        old_files.push(TestFile {
            name: rel,
            content: bytes.clone(),
            chunks: vec![(cid, adler, 64, 0)],
        });
        let bucket = i % 4;
        new_chunks_per_file[bucket].push((cid, adler, 64, old_offsets[bucket]));
        old_offsets[bucket] += 64;
        new_bytes_per_file[bucket].extend_from_slice(&bytes);
    }
    let old_manifest = serialize_manifest_for(&old_files, DEPOT_ID, 100);
    std::fs::write(out.join(".DepotDownloader/731_100.manifest"), &old_manifest).unwrap();

    let mut new_files = Vec::new();
    for bucket in 0..4 {
        new_files.push(TestFile {
            name: format!("new/pack_{bucket}.bin"),
            content: new_bytes_per_file[bucket].clone(),
            chunks: new_chunks_per_file[bucket].clone(),
        });
    }
    let new_manifest = serialize_manifest_for(&new_files, DEPOT_ID, 200);
    let mpath = tmp.path().join("731_200.manifest");
    std::fs::write(&mpath, &new_manifest).unwrap();

    struct HttpCounter(Arc<AtomicUsize>);
    impl wiremock::Respond for HttpCounter {
        fn respond(&self, _req: &wiremock::Request) -> ResponseTemplate {
            self.0.fetch_add(1, Ordering::SeqCst);
            ResponseTemplate::new(404)
        }
    }
    let cdn = MockServer::start().await;
    let http_hits = Arc::new(AtomicUsize::new(0));
    Mock::given(method("GET"))
        .respond_with(HttpCounter(http_hits.clone()))
        .mount(&cdn)
        .await;

    let mut cmd = std::process::Command::new("sh");
    cmd.args(["-c", "ulimit -n 300; exec \"$@\"", "omega-nofile-test"])
        .arg(env!("CARGO_BIN_EXE_omega_factor"))
        .args([
            "-app",
            "480",
            "-depot",
            &DEPOT_ID.to_string(),
            "-manifest",
            "200",
            "-manifestfile",
            mpath.to_str().unwrap(),
            "-dir",
            out.to_str().unwrap(),
            "-depotkey",
            &hex(&KEY),
            "-cdn-server",
            &format!("http://{}", cdn.address()),
        ]);
    let output = cmd.output().unwrap();
    let stdout = String::from_utf8_lossy(&output.stdout);
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(
        output.status.success(),
        "expected scattered reuse to succeed under RLIMIT_NOFILE=300 (hits={})\nstdout:\n{stdout}\nstderr:\n{stderr}",
        http_hits.load(Ordering::SeqCst)
    );
    assert_eq!(
        http_hits.load(Ordering::SeqCst),
        0,
        "expected 0 redownload requests when all 350 chunks exist locally"
    );
    for (bucket, expected) in new_bytes_per_file.iter().enumerate() {
        assert_eq!(
            std::fs::read(out.join(format!("new/pack_{bucket}.bin"))).unwrap(),
            *expected
        );
    }
}

/// Flip one payload byte in the middle of a wire chunk: breaks decrypt/
/// Adler verification, not HTTP framing.
fn tampered_wire(wire: &[u8]) -> Vec<u8> {
    let mut bad = wire.to_vec();
    let mid = bad.len() / 2;
    bad[mid] ^= 0xFF;
    bad
}

async fn mount_tampered_chunks(server: &MockServer, wires: &[(ChunkId, Vec<u8>)]) {
    for (id, wire) in wires {
        let hex_id = id.to_string();
        Mock::given(method("GET"))
            .and(path(format!("/depot/{DEPOT_ID}/chunk/{hex_id}")))
            .respond_with(ResponseTemplate::new(200).set_body_bytes(tampered_wire(wire)))
            .mount(server)
            .await;
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn tampered_chunk_wire_fails_over_to_good_server() {
    let (manifest_bytes, wires, expected) = build_fixture();
    let bad = MockServer::start().await;
    let good = MockServer::start().await;
    mount_tampered_chunks(&bad, &wires).await;
    mount_chunks(&good, &wires).await;

    let dir = tempfile::tempdir().unwrap();
    let manifest_path = dir
        .path()
        .join(format!("{DEPOT_ID}_{MANIFEST_GID}.manifest"));
    std::fs::write(&manifest_path, &manifest_bytes).unwrap();
    let out_dir = dir.path().join("out");

    let mut req = JobRequest::new(480, out_dir.clone());
    req.depots = vec![DepotSpec {
        depot_id: DEPOT_ID,
        manifest_id: MANIFEST_GID,
        manifest_path,
        key_hex: hex(&KEY),
    }];
    req.max_concurrency = 2;
    req.servers = ServerSource::Explicit(vec![
        Server::parse_explicit(&format!("http://{}", bad.address())).unwrap(),
        Server::parse_explicit(&format!("http://{}", good.address())).unwrap(),
    ]);

    let (tx, drain) = drain_events();
    let report = omega_factor::run_job(req, Control::new(2), tx)
        .await
        .expect("job runs");
    let _ = drain.await.unwrap();

    let bad_hits = bad.received_requests().await.unwrap().len();
    let good_hits = good.received_requests().await.unwrap().len();
    assert!(
        report.success(),
        "tampered-wire failover failed: {report:?}"
    );
    for (name, want) in &expected {
        assert_eq!(&std::fs::read(out_dir.join(name)).unwrap(), want);
    }
    assert!(
        bad_hits >= 1,
        "bad server should have been tried (hits={bad_hits})"
    );
    assert!(
        good_hits >= 1,
        "good server should have served after tamper (hits={good_hits})"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn all_servers_tampered_refuses_to_commit() {
    let (manifest_bytes, wires, _expected) = build_fixture();
    let bad = MockServer::start().await;
    mount_tampered_chunks(&bad, &wires).await;

    let dir = tempfile::tempdir().unwrap();
    let manifest_path = dir
        .path()
        .join(format!("{DEPOT_ID}_{MANIFEST_GID}.manifest"));
    std::fs::write(&manifest_path, &manifest_bytes).unwrap();
    let out_dir = dir.path().join("out");

    let mut req = JobRequest::new(480, out_dir.clone());
    req.depots = vec![DepotSpec {
        depot_id: DEPOT_ID,
        manifest_id: MANIFEST_GID,
        manifest_path,
        key_hex: hex(&KEY),
    }];
    req.servers = ServerSource::Explicit(vec![Server::parse_explicit(&format!(
        "http://{}",
        bad.address()
    ))
    .unwrap()]);

    let (tx, drain) = drain_events();
    let report = omega_factor::run_job(req, Control::new(2), tx)
        .await
        .expect("job runs and reports failure");
    let _ = drain.await.unwrap();

    assert!(!report.success(), "all-corrupt job must fail: {report:?}");
    assert!(
        !out_dir.join("hello.txt").exists(),
        "destination must not exist when every server serves tampered chunks"
    );
    assert!(!out_dir.join("data.bin").exists());
}

#[tokio::test(flavor = "multi_thread")]
async fn cancelled_download_preserves_staging_and_resume_completes() {
    use std::collections::HashMap;
    use std::time::Duration;
    use tokio::io::{AsyncReadExt, AsyncWriteExt};

    // One file, four chunks, served drip-by-drip over loopback TCP.
    let mut plaintext = Vec::new();
    let mut wires_by_hex: HashMap<String, Vec<u8>> = HashMap::new();
    let mut chunk_metas = Vec::new();
    let mut offset = 0u64;
    for i in 0..4u8 {
        let part = pattern(40 + i, 16 * 1024);
        let (cid, wire) = make_wire_chunk(&part);
        wires_by_hex.insert(cid.to_string(), wire);
        chunk_metas.push((
            cid,
            SteamAdler32::compute(&part).0,
            part.len() as u32,
            offset,
        ));
        offset += part.len() as u64;
        plaintext.extend_from_slice(&part);
    }
    let manifest_bytes = serialize_manifest(&[TestFile {
        name: "trickle.bin".into(),
        content: plaintext.clone(),
        chunks: chunk_metas,
    }]);

    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let srv_task = tokio::spawn(async move {
        loop {
            let Ok((mut sock, _)) = listener.accept().await else {
                break;
            };
            let wires = wires_by_hex.clone();
            tokio::spawn(async move {
                let mut buf = vec![0u8; 8192];
                let mut req = Vec::new();
                let _ = tokio::time::timeout(Duration::from_secs(5), async {
                    while !req.windows(4).any(|w| w == b"\r\n\r\n") && req.len() < 8192 {
                        match sock.read(&mut buf).await {
                            Ok(0) | Err(_) => break,
                            Ok(n) => req.extend_from_slice(&buf[..n]),
                        }
                    }
                })
                .await;
                let text = String::from_utf8_lossy(&req);
                let Some(wire) = text.split_whitespace().find_map(|tok| {
                    wires.get(tok.trim_matches('/').rsplit('/').next().unwrap_or(""))
                }) else {
                    let _ = sock
                        .write_all(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
                        .await;
                    return;
                };
                let hdr = format!(
                    "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                    wire.len()
                );
                if sock.write_all(hdr.as_bytes()).await.is_err() {
                    return;
                }
                let pieces = 8usize;
                let step = wire.len().div_ceil(pieces);
                for piece in wire.chunks(step) {
                    if sock.write_all(piece).await.is_err() {
                        return;
                    }
                    let _ = sock.flush().await;
                    tokio::time::sleep(Duration::from_millis(120)).await;
                }
            });
        }
    });

    let tmp = tempfile::tempdir().unwrap();
    let mp = tmp.path().join("731.manifest");
    std::fs::write(&mp, &manifest_bytes).unwrap();
    let out = tmp.path().join("out");

    let mk_req = || {
        let mut req = JobRequest::new(480, out.clone());
        req.depots = vec![DepotSpec {
            depot_id: DEPOT_ID,
            manifest_id: MANIFEST_GID,
            manifest_path: mp.clone(),
            key_hex: hex(&KEY),
        }];
        req.max_concurrency = 2;
        req.servers =
            ServerSource::Explicit(vec![
                Server::parse_explicit(&format!("http://{addr}")).unwrap()
            ]);
        req
    };

    let control = Control::new(2);
    let (tx, _drain) = drain_events();
    let job = tokio::spawn(omega_factor::run_job(mk_req(), control.clone(), tx));

    // Poll until staging exists (prepare creates/truncates .part before fetching).
    let part_path = out
        .join(".omega")
        .join("staging")
        .join(DEPOT_ID.to_string())
        .join("0.part");
    let deadline = std::time::Instant::now() + Duration::from_secs(15);
    while !part_path.exists() {
        assert!(
            std::time::Instant::now() < deadline,
            "staging .part never appeared"
        );
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
    control.cancel();
    let first = tokio::time::timeout(Duration::from_secs(15), job)
        .await
        .expect("cancelled job must finish promptly");
    match first {
        Ok(Ok(report)) => assert!(!report.success(), "cancelled job must not succeed"),
        Ok(Err(_)) => {}
        Err(join_err) => panic!("cancelled job task failed to join: {join_err}"),
    }
    assert!(
        part_path.exists(),
        "staging .part must survive cancellation"
    );
    assert!(
        !out.join("trickle.bin").exists(),
        "destination must not exist after cancelled download"
    );

    // Resume with a fresh control completes from staging.
    let (tx2, _drain2) = drain_events();
    let report = omega_factor::run_job(mk_req(), Control::new(2), tx2)
        .await
        .expect("resume job runs");
    srv_task.abort();
    assert!(report.success(), "resume after cancel failed: {report:?}");
    assert_eq!(std::fs::read(out.join("trickle.bin")).unwrap(), plaintext);
}

#[tokio::test(flavor = "multi_thread")]
async fn staging_write_failure_preserves_existing_destination() {
    let payload = pattern(77, 4_096);
    let (cid, wire) = make_wire_chunk(&payload);
    let manifest_bytes = serialize_manifest(&[TestFile {
        name: "app.bin".into(),
        content: payload.clone(),
        chunks: vec![(
            cid,
            SteamAdler32::compute(&payload).0,
            payload.len() as u32,
            0,
        )],
    }]);

    let srv = MockServer::start().await;
    mount_chunks(&srv, &[(cid, wire)]).await;

    let dir = tempfile::tempdir().unwrap();
    let manifest_path = dir.path().join("731.manifest");
    std::fs::write(&manifest_path, &manifest_bytes).unwrap();
    let out = dir.path().join("install");

    // Pre-existing destination that must survive the failed job untouched.
    std::fs::create_dir_all(&out).unwrap();
    std::fs::write(out.join("app.bin"), b"OLD-DEST-BYTES").unwrap();
    // Obstruct staging: a directory where the first file's .part must open.
    let staging_file = out
        .join(".omega")
        .join("staging")
        .join(DEPOT_ID.to_string())
        .join("0.part");
    std::fs::create_dir_all(staging_file.parent().unwrap()).unwrap();
    std::fs::create_dir(&staging_file).unwrap();

    let mut req = JobRequest::new(480, out.clone());
    req.depots = vec![DepotSpec {
        depot_id: DEPOT_ID,
        manifest_id: MANIFEST_GID,
        manifest_path: manifest_path.clone(),
        key_hex: hex(&KEY),
    }];
    req.servers = ServerSource::Explicit(vec![Server::parse_explicit(&format!(
        "http://{}",
        srv.address()
    ))
    .unwrap()]);

    let (tx, drain) = drain_events();
    let result = omega_factor::run_job(req, Control::new(2), tx).await;
    let _ = drain.await.unwrap();
    if let Ok(report) = &result {
        assert!(!report.success(), "job must fail: {report:?}");
    }
    assert_eq!(
        std::fs::read(out.join("app.bin")).unwrap(),
        b"OLD-DEST-BYTES",
        "existing destination must be untouched when staging write fails"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn probe_hash_emits_gradual_verified_progress() {
    // Intact 8 MiB file (8 x 1 MiB chunks) pre-written at the destination:
    // the job probe-hashes it (whole match -> skip). Gradual accounting
    // must surface a Progress event with 0 < verified_bytes < final
    // BEFORE the file's FileSkipped event, and the final job verified
    // total must equal exactly the probe's hashed bytes (skip path: no
    // commit-time double count).
    let chunk_len = 1024 * 1024;
    let mut content = Vec::new();
    let mut wires = Vec::new();
    let mut metas = Vec::new();
    let mut offset = 0u64;
    for i in 0..8u8 {
        let part = pattern(10 + i, chunk_len);
        let (id, wire) = make_wire_chunk(&part);
        metas.push((
            id,
            SteamAdler32::compute(&part).0,
            part.len() as u32,
            offset,
        ));
        wires.push((id, wire));
        offset += part.len() as u64;
        content.extend_from_slice(&part);
    }
    let manifest_bytes = serialize_manifest(&[TestFile {
        name: "big.bin".into(),
        content: content.clone(),
        chunks: metas,
    }]);

    let dir = tempfile::tempdir().unwrap();
    let manifest_path = dir
        .path()
        .join(format!("{DEPOT_ID}_{MANIFEST_GID}.manifest"));
    std::fs::write(&manifest_path, &manifest_bytes).unwrap();
    let out_dir = dir.path().join("out");
    std::fs::create_dir_all(&out_dir).unwrap();
    std::fs::write(out_dir.join("big.bin"), &content).unwrap();

    let srv = MockServer::start().await;
    mount_chunks(&srv, &wires).await;

    let mut req = JobRequest::new(480, out_dir.clone());
    req.depots = vec![DepotSpec {
        depot_id: DEPOT_ID,
        manifest_id: MANIFEST_GID,
        manifest_path,
        key_hex: hex(&KEY),
    }];
    req.servers = ServerSource::Explicit(vec![Server::parse_explicit(&format!(
        "http://{}",
        srv.address()
    ))
    .unwrap()]);

    let (tx, drain) = drain_events();
    let report = omega_factor::run_job(req, Control::new(2), tx)
        .await
        .expect("job runs");
    let events = drain.await.unwrap();
    assert!(report.success(), "intact-file job failed: {report:?}");

    let final_verified = events.iter().find_map(|e| match e {
        OmegaEvent::JobFinished { verified_bytes, .. } => Some(*verified_bytes),
        _ => None,
    });
    assert_eq!(final_verified, Some(content.len() as u64));

    let gradual_idx = events.iter().position(|e| {
        matches!(e, OmegaEvent::Progress { verified_bytes, .. }
            if *verified_bytes > 0 && Some(*verified_bytes) < final_verified)
    });
    let skipped_idx = events.iter().position(
        |e| matches!(e, OmegaEvent::FileSkipped { filename, .. } if filename == "big.bin"),
    );
    assert!(
        gradual_idx.is_some() && skipped_idx.is_some() && gradual_idx < skipped_idx,
        "expected a gradual Progress before FileSkipped (gradual={gradual_idx:?} skipped={skipped_idx:?})"
    );

    // In-flight hashing counter: positive while the probe runs, back to
    // 0 after it (FileSkipped), and 0 in the final Progress snapshot.
    let hashing_at_gradual = match &events[gradual_idx.unwrap()] {
        OmegaEvent::Progress { hashing_bytes, .. } => *hashing_bytes,
        other => panic!("gradual event must be Progress, got {other:?}"),
    };
    assert!(
        hashing_at_gradual > 0,
        "intermediate Progress must carry hashing_bytes > 0, got {hashing_at_gradual}"
    );
    let post_skip_zero = events[skipped_idx.unwrap()..].iter().any(|e| {
        matches!(
            e,
            OmegaEvent::Progress {
                hashing_bytes: 0,
                ..
            }
        )
    });
    assert!(
        post_skip_zero,
        "expected a post-probe Progress with hashing_bytes == 0"
    );
    let final_hashing = events.iter().rev().find_map(|e| match e {
        OmegaEvent::Progress { hashing_bytes, .. } => Some(*hashing_bytes),
        _ => None,
    });
    assert_eq!(final_hashing, Some(0));
}
