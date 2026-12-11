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

/// Like `serialize_manifest` but with explicit metadata depot/GID, for
/// tests whose specs use non-default ids (the engine validates metadata
/// against the spec, as with real manifests).
fn serialize_manifest_for(files: &[TestFile], depot_id: u32, gid: u64) -> Vec<u8> {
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
    assert!(report.wire_bytes > 0);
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
    let verified = events.iter().find_map(|e| {
        if let OmegaEvent::Progress { verified_bytes, .. } = e {
            Some(*verified_bytes)
        } else {
            None
        }
    });
    assert!(
        verified.unwrap_or(0) > 0,
        "final assembled-file SHA-1 verification should count as verified_bytes"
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
