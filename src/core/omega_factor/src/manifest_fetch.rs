//! `manifest` subcommand support: resolve a manifest request code (MRC) over
//! an anonymous CM session, download the (ZIP-wrapped) manifest from the CDN,
//! validate identity/structure (and filename decryption when a depot key is
//! supplied), then save the unwrapped bytes.
//!
//! Two-phase by design: every target is downloaded and validated before any
//! file is written, so a failure mid-list never leaves a partial set of
//! freshly-written manifests behind.

use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::Arc;
use std::time::{Duration, Instant};

use serde_json::{json, Value};
use steamroom::depot::{
    AppId as SteamAppId, DepotId as SteamDepotId, ManifestId as SteamManifestId,
};
use tokio_util::sync::CancellationToken;

use crate::cdn::Server;
use crate::manifest::DepotManifest;
use crate::session::{
    validate_proxy_url, AnonymousCmSession, AnonymousTokenBroker, RpcOutcome, TokenBroker,
};
use crate::types::{DepotId as OmegaDepotId, ManifestId as OmegaManifestId};

/// Overall deadline for the single MRC service-method call.
const MRC_DEADLINE: Duration = Duration::from_secs(45);
/// Hard cap on a downloaded manifest payload (CDN manifests are far smaller;
/// this only guards against a hostile/broken endpoint streaming unbounded
/// bytes into memory).
const MAX_MANIFEST_BYTES: u64 = 512 * 1024 * 1024;

#[derive(Debug, Clone)]
pub struct ManifestFetchOptions {
    pub proxy: Option<String>,
    pub cell_id: u32,
    pub login_id: Option<u32>,
    pub branch: Option<String>,
    pub use_lancache: bool,
    pub cdn_servers: Vec<String>,
    pub cancel: CancellationToken,
}

#[derive(Debug, Clone)]
pub enum ManifestDest {
    Directory(PathBuf),
    SingleFile(PathBuf),
}

/// Where the resolved server list came from; governs whether a missing MRC
/// is skippable (explicit/Lancache servers serve without one).
#[derive(Clone, Copy, PartialEq, Eq)]
enum SourceKind {
    Explicit,
    Lancache,
    Directory,
}

fn manifest_url(server: &Server, depot_id: u32, manifest_id: u64, mrc: u64) -> String {
    let scheme = if server.https { "https" } else { "http" };
    let host = if server.host.contains(':') && !server.host.starts_with('[') {
        format!("[{}]", server.host)
    } else {
        server.host.clone()
    };
    if mrc > 0 {
        format!(
            "{scheme}://{host}:{}/depot/{depot_id}/manifest/{manifest_id}/5/{mrc}",
            server.port
        )
    } else {
        format!(
            "{scheme}://{host}:{}/depot/{depot_id}/manifest/{manifest_id}",
            server.port
        )
    }
}

fn validate_manifest(
    bytes: &[u8],
    depot_id: u32,
    manifest_id: u64,
) -> Result<DepotManifest, String> {
    let parsed = DepotManifest::parse(bytes).map_err(|e| e.to_string())?;
    if !parsed.matches_identity(OmegaDepotId(depot_id), OmegaManifestId(manifest_id)) {
        return Err(format!(
            "manifest identity mismatch for depot {depot_id} manifest {manifest_id}"
        ));
    }
    parsed.validate_structure().map_err(|e| e.to_string())?;
    Ok(parsed)
}

enum AttemptFailure {
    Cancelled,
    TooLarge,
    Http(u16),
    Network(String),
}

async fn attempt_once(
    client: &reqwest::Client,
    url: &str,
    server: &Server,
    cancel: &CancellationToken,
) -> Result<Vec<u8>, AttemptFailure> {
    let mut req = client.get(url);
    if server.vhost != server.host {
        req = req.header(reqwest::header::HOST, &server.vhost);
    }
    let resp = tokio::select! {
        biased;
        _ = cancel.cancelled() => return Err(AttemptFailure::Cancelled),
        r = req.send() => r,
    }
    .map_err(|e| AttemptFailure::Network(e.without_url().to_string()))?;
    read_response(resp, cancel, MAX_MANIFEST_BYTES).await
}

async fn read_response(
    mut resp: reqwest::Response,
    cancel: &CancellationToken,
    limit: u64,
) -> Result<Vec<u8>, AttemptFailure> {
    let status = resp.status();
    if !status.is_success() {
        return Err(AttemptFailure::Http(status.as_u16()));
    }
    if resp.content_length().is_some_and(|len| len > limit) {
        return Err(AttemptFailure::TooLarge);
    }
    let mut bytes = Vec::new();
    loop {
        let chunk = tokio::select! {
            biased;
            _ = cancel.cancelled() => return Err(AttemptFailure::Cancelled),
            r = resp.chunk() => r,
        }
        .map_err(|e| AttemptFailure::Network(e.without_url().to_string()))?;
        let Some(chunk) = chunk else { return Ok(bytes) };
        if chunk.len() as u64 > limit - bytes.len() as u64 {
            return Err(AttemptFailure::TooLarge);
        }
        bytes.extend_from_slice(&chunk);
    }
}

fn too_large_msg(depot_id: u32, manifest_id: u64) -> String {
    format!("manifest download exceeds size cap for depot {depot_id} manifest {manifest_id}")
}

#[allow(clippy::too_many_arguments)] // wiremock-testable helper; fixed brief signature
async fn download_manifest_bytes(
    client: &reqwest::Client,
    servers: &[Server],
    depot_id: u32,
    manifest_id: u64,
    mrc: u64,
    app_id: u32,
    broker: Option<&dyn TokenBroker>,
    cancel: &CancellationToken,
) -> Result<Vec<u8>, String> {
    let mut last_err: Option<String> = None;
    for server in servers {
        let url = manifest_url(server, depot_id, manifest_id, mrc);
        match attempt_once(client, &url, server, cancel).await {
            Ok(bytes) => return Ok(bytes),
            Err(AttemptFailure::Cancelled) => return Err("cancelled".to_owned()),
            Err(AttemptFailure::TooLarge) => return Err(too_large_msg(depot_id, manifest_id)),
            Err(AttemptFailure::Network(e)) => {
                last_err = Some(e);
            }
            Err(AttemptFailure::Http(status)) => {
                last_err = Some(format!(
                    "manifest download failed for depot {depot_id} manifest {manifest_id}: HTTP {status}"
                ));
                if status == 401 || status == 403 {
                    if let Some(broker) = broker {
                        match broker.get_token(app_id, depot_id, &server.vhost).await {
                            Ok(Some(suffix)) if !suffix.is_empty() => {
                                let suffix = if suffix.starts_with('?') {
                                    suffix
                                } else {
                                    format!("?{suffix}")
                                };
                                let retry_url = format!("{url}{suffix}");
                                match attempt_once(client, &retry_url, server, cancel).await {
                                    Ok(bytes) => return Ok(bytes),
                                    Err(AttemptFailure::Cancelled) => {
                                        return Err("cancelled".to_owned())
                                    }
                                    Err(AttemptFailure::TooLarge) => {
                                        return Err(too_large_msg(depot_id, manifest_id))
                                    }
                                    Err(AttemptFailure::Http(s2)) => {
                                        last_err = Some(format!(
                                            "manifest download failed for depot {depot_id} manifest {manifest_id}: HTTP {s2}"
                                        ));
                                    }
                                    Err(AttemptFailure::Network(e)) => {
                                        last_err = Some(e);
                                    }
                                }
                            }
                            Ok(_) => {}
                            Err(e) => {
                                if e == "cancelled" {
                                    return Err(e);
                                }
                                last_err = Some(e);
                            }
                        }
                    }
                }
            }
        }
    }
    Err(last_err.unwrap_or_else(|| "manifest download failed".to_owned()))
}

async fn resolve_directory_servers(
    client: &reqwest::Client,
    opts: &ManifestFetchOptions,
) -> Result<Vec<Server>, String> {
    crate::cdn::fetch_directory_cached_from(
        client,
        crate::cdn::DIRECTORY_URL,
        opts.cell_id,
        opts.proxy.as_deref(),
        crate::cdn::default_dir_cache_path().as_deref(),
    )
    .await
    .map(|(servers, _hints)| servers)
    .map_err(|e| e.to_string())
}

struct Prepared {
    depot_id: u32,
    manifest_id: u64,
    mrc_used: bool,
    cdn_bytes: Vec<u8>,
    filenames_encrypted: bool,
    file_count: usize,
    total_uncompressed_bytes: u64,
}

/// Fetch (and validate) manifests for `(depot_id, manifest_id)` targets of
/// `app_id`, saving unwrapped bytes under `dest` only after every target has
/// downloaded and validated. `keys` maps depot id -> hex depot key for
/// filename-decryption verification (saved bytes are unchanged either way).
pub async fn fetch_manifests(
    app_id: u32,
    targets: &[(u32, u64)],
    opts: &ManifestFetchOptions,
    dest: &ManifestDest,
    keys: &HashMap<u32, String>,
) -> Result<Value, String> {
    // Validate proxy configuration before any network activity; the error
    // string passes through unchanged.
    if let Some(proxy_url) = &opts.proxy {
        validate_proxy_url(proxy_url, true)?;
    }
    if matches!(dest, ManifestDest::SingleFile(_)) && targets.len() != 1 {
        return Err("single-file manifest destination requires exactly one target".to_owned());
    }

    let mut session = AnonymousCmSession::new(opts.cell_id, opts.login_id);
    session.with_proxy(opts.proxy.clone());
    session.with_cancel(opts.cancel.clone());

    // Resolve the CDN server list exactly once.
    let client = crate::fetcher::build_client(opts.proxy.as_deref()).map_err(|e| e.to_string())?;
    let (mut servers, kind) = if !opts.cdn_servers.is_empty() {
        let mut explicit = Vec::new();
        for addr in &opts.cdn_servers {
            explicit.push(Server::parse_explicit(addr).map_err(|e| e.to_string())?);
        }
        (explicit, SourceKind::Explicit)
    } else if opts.use_lancache {
        match crate::cdn::lancache_detect() {
            Some(ip) => (vec![crate::cdn::lancache_server(ip)], SourceKind::Lancache),
            None => (
                resolve_directory_servers(&client, opts).await?,
                SourceKind::Directory,
            ),
        }
    } else {
        (
            resolve_directory_servers(&client, opts).await?,
            SourceKind::Directory,
        )
    };
    servers.retain(|s| s.serves_app(app_id));
    if servers.is_empty() {
        return Err(format!("no CDN servers serve app {app_id}"));
    }

    // Phase 1: resolve MRC, download, and validate EVERY target before
    // writing anything.
    let branch_owned = opts.branch.clone().unwrap_or_else(|| "public".to_owned());
    // Token broker constructed lazily (first download); construction itself
    // is IO-free — the CM login happens on the first 401/403 mint.
    let mut broker: Option<Arc<AnonymousTokenBroker>> = None;
    let mut prepared: Vec<Prepared> = Vec::new();
    let mut remaining = MAX_MANIFEST_BYTES;
    for &(depot_id, manifest_id) in targets {
        let (outcome, _) = session
            .call_with_reconnect(
                "get_manifest_request_code",
                Instant::now() + MRC_DEADLINE,
                "CM get_manifest_request_code failed after bounded retries",
                None,
                |c| {
                    let branch = branch_owned.clone();
                    Box::pin(async move {
                        c.get_manifest_request_code(
                            SteamAppId(app_id),
                            SteamDepotId(depot_id),
                            SteamManifestId(manifest_id),
                            Some(branch.as_str()),
                            None,
                        )
                        .await
                    })
                },
            )
            .await?;
        let mrc = match outcome {
            RpcOutcome::DefinitiveNegative => {
                return Err(format!(
                    "manifest request code denied for depot {depot_id} manifest {manifest_id}"
                ));
            }
            RpcOutcome::Success(None) => {
                if matches!(kind, SourceKind::Explicit | SourceKind::Lancache) {
                    0
                } else {
                    return Err(format!(
                        "no manifest request code for depot {depot_id} manifest {manifest_id}"
                    ));
                }
            }
            RpcOutcome::Success(Some(mrc)) => mrc,
        };

        if broker.is_none() {
            broker = Some(Arc::new(
                AnonymousTokenBroker::new(opts.cell_id, opts.login_id)
                    .with_proxy(opts.proxy.clone())
                    .with_cancel(opts.cancel.clone()),
            ));
        }
        let cdn_bytes = download_manifest_bytes(
            &client,
            &servers,
            depot_id,
            manifest_id,
            mrc,
            app_id,
            broker.as_deref().map(|b| b as &dyn TokenBroker),
            &opts.cancel,
        )
        .await?;

        remaining = remaining
            .checked_sub(cdn_bytes.len() as u64)
            .ok_or("manifest batch exceeds size cap; split the request")?;
        let parsed = validate_manifest(&cdn_bytes, depot_id, manifest_id)?;
        let info = Prepared {
            depot_id,
            manifest_id,
            mrc_used: mrc != 0,
            cdn_bytes,
            filenames_encrypted: parsed.filenames_encrypted,
            file_count: parsed.files.len(),
            total_uncompressed_bytes: parsed
                .files
                .iter()
                .map(|f| f.size)
                .fold(0, u64::saturating_add),
        };
        drop(parsed);
        if let Some(hex) = keys.get(&depot_id) {
            let key = crate::engine::parse_depot_key(hex).map_err(|e| e.to_string())?;
            // Decrypt-names verification only; the saved bytes are unchanged.
            crate::engine::load_manifest(&info.cdn_bytes, &key).map_err(|e| e.to_string())?;
        }
        prepared.push(info);
    }

    // Phase 2: write the unwrapped manifests.
    let mut entries = Vec::new();
    for p in prepared {
        let unwrapped =
            crate::manifest::unwrap_cdn_manifest(&p.cdn_bytes).map_err(|e| e.to_string())?;
        let path = match dest {
            ManifestDest::SingleFile(path) => path.clone(),
            ManifestDest::Directory(dir) => {
                dir.join(format!("{}_{}.manifest", p.depot_id, p.manifest_id))
            }
        };
        if let Some(parent) = path.parent() {
            if !parent.as_os_str().is_empty() {
                std::fs::create_dir_all(parent).map_err(|e| e.to_string())?;
            }
        }
        crate::depot_config::write_atomic(&path, &unwrapped).map_err(|e| e.to_string())?;
        entries.push(json!({
            "depot_id": p.depot_id,
            "manifest_id": p.manifest_id,
            "path": path.to_string_lossy(),
            "bytes": unwrapped.len() as u64,
            "mrc_used": p.mrc_used,
            "filenames_encrypted": p.filenames_encrypted,
            "file_count": p.file_count,
            "total_uncompressed_bytes": p.total_uncompressed_bytes,
        }));
    }

    Ok(json!({"manifests": entries}))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicUsize, Ordering};

    use crate::session::{TokenBroker, TokenFuture};
    use wiremock::matchers::{method, path_regex, query_param};
    use wiremock::{Mock, MockServer, ResponseTemplate};

    // --- synthetic manifest builder (pattern from manifest.rs tests) ---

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

    fn synthetic_manifest(depot_id: u32, manifest_id: u64) -> Vec<u8> {
        let mut chunk = Vec::new();
        len_field(&mut chunk, 1, &[7u8; 20]);
        fixed32_field(&mut chunk, 2, 0x1122_3344);
        varint_field(&mut chunk, 3, 0);
        varint_field(&mut chunk, 4, 100);
        varint_field(&mut chunk, 5, 42);
        let mut mapping = Vec::new();
        len_field(&mut mapping, 1, b"bin\\game.exe");
        varint_field(&mut mapping, 2, 100);
        varint_field(&mut mapping, 3, 0x20);
        len_field(&mut mapping, 5, &[9u8; 20]);
        len_field(&mut mapping, 6, &chunk);
        let mut payload = Vec::new();
        len_field(&mut payload, 1, &mapping);
        let mut metadata = Vec::new();
        varint_field(&mut metadata, 1, u64::from(depot_id));
        varint_field(&mut metadata, 2, manifest_id);
        varint_field(&mut metadata, 5, 100);
        varint_field(&mut metadata, 6, 42);
        let mut out = Vec::new();
        for (magic, section) in [(0x1B81_B817u32, &payload), (0x1F4D_B10Bu32, &metadata)] {
            out.extend_from_slice(&magic.to_le_bytes());
            out.extend_from_slice(&(section.len() as u32).to_le_bytes());
            out.extend_from_slice(section);
        }
        out.extend_from_slice(&0xD64B_F064u32.to_le_bytes());
        out
    }

    fn zip_wrap(raw: &[u8], entry_name: &str) -> Vec<u8> {
        let mut cursor = std::io::Cursor::new(Vec::new());
        {
            let mut zw = zip::ZipWriter::new(&mut cursor);
            let opts = zip::write::SimpleFileOptions::default();
            zw.start_file(entry_name, opts).unwrap();
            std::io::Write::write_all(&mut zw, raw).unwrap();
            zw.finish().unwrap();
        }
        cursor.into_inner()
    }

    #[test]
    fn manifest_url_formats() {
        let server = Server::parse_explicit("http://127.0.0.1:8080").unwrap();
        assert_eq!(
            manifest_url(&server, 481, 111, 999),
            "http://127.0.0.1:8080/depot/481/manifest/111/5/999"
        );
        assert_eq!(
            manifest_url(&server, 481, 111, 0),
            "http://127.0.0.1:8080/depot/481/manifest/111"
        );
    }

    #[test]
    fn manifest_url_ipv6_host_bracketed() {
        let server = Server::parse_explicit("http://[::1]:9000").unwrap();
        assert_eq!(
            manifest_url(&server, 481, 111, 7),
            "http://[::1]:9000/depot/481/manifest/111/5/7"
        );
    }

    #[test]
    fn validate_manifest_ok_and_identity_mismatch() {
        let bytes = synthetic_manifest(481, 111);
        let parsed = validate_manifest(&bytes, 481, 111).unwrap();
        assert_eq!(parsed.files.len(), 1);
        assert_eq!(parsed.files[0].size, 100);

        let wrong_depot = validate_manifest(&bytes, 482, 111).unwrap_err();
        assert!(wrong_depot.contains("identity mismatch"), "{wrong_depot}");
        let wrong_gid = validate_manifest(&bytes, 481, 999).unwrap_err();
        assert!(wrong_gid.contains("identity mismatch"), "{wrong_gid}");
    }

    #[test]
    fn unwrap_passthrough_and_zip() {
        let raw = synthetic_manifest(481, 111);
        assert_eq!(crate::manifest::unwrap_cdn_manifest(&raw).unwrap(), raw);
        let zipped = zip_wrap(&raw, "481_111.manifest");
        assert_eq!(crate::manifest::unwrap_cdn_manifest(&zipped).unwrap(), raw);
    }

    #[tokio::test]
    async fn stops_chunked_body_before_eof_and_omits_request_secrets() {
        use tokio::io::{AsyncReadExt, AsyncWriteExt};
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let base = format!("http://{}", listener.local_addr().unwrap());
        let server = Server::parse_explicit(&base).unwrap();
        let url = format!("{base}/secret-mrc?token=secret-token");
        let client = reqwest::Client::builder().no_proxy().build().unwrap();
        let cancel = CancellationToken::new();
        let task = tokio::spawn(async move {
            let (mut stream, _) = listener.accept().await.unwrap();
            assert!(stream.read(&mut [0; 1024]).await.unwrap() > 0);
            stream
                .write_all(
                    b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n3\r\nabc\r\n2\r\nde\r\n",
                )
                .await
                .unwrap();
            let _ = stream.read(&mut [0; 1]).await;
        });
        let resp = client.get(&url).send().await.unwrap();
        assert!(matches!(
            tokio::time::timeout(
                std::time::Duration::from_secs(2),
                read_response(resp, &cancel, 4)
            )
            .await,
            Ok(Err(AttemptFailure::TooLarge))
        ));
        task.await.unwrap();
        let Err(AttemptFailure::Network(msg)) = attempt_once(&client, &url, &server, &cancel).await
        else {
            panic!("expected connection error")
        };
        assert!(!msg.contains("secret"));
    }

    struct CountingBroker {
        calls: AtomicUsize,
    }

    impl TokenBroker for CountingBroker {
        fn get_token(&self, _app_id: u32, _depot_id: u32, _host: &str) -> TokenFuture<'_> {
            self.calls.fetch_add(1, Ordering::SeqCst);
            Box::pin(async move { Ok(Some("?__token__=tok123".to_owned())) })
        }
    }

    #[tokio::test]
    async fn wiremock_download_zip_wrapped_manifest() {
        let raw = synthetic_manifest(481, 111);
        let zipped = zip_wrap(&raw, "481_111.manifest");
        let server = MockServer::start().await;
        Mock::given(method("GET"))
            .and(path_regex("^/depot/481/manifest/111/5/999$"))
            .respond_with(ResponseTemplate::new(200).set_body_bytes(zipped.clone()))
            .mount(&server)
            .await;
        let explicit = Server::parse_explicit(&format!("http://{}", server.address())).unwrap();
        let client = reqwest::Client::new();
        let cancel = CancellationToken::new();
        let bytes =
            download_manifest_bytes(&client, &[explicit], 481, 111, 999, 480, None, &cancel)
                .await
                .unwrap();
        assert_eq!(bytes, zipped);
        // Unwrap + validate the downloaded payload end to end.
        let unwrapped = crate::manifest::unwrap_cdn_manifest(&bytes).unwrap();
        assert_eq!(unwrapped, raw);
        let parsed = validate_manifest(&bytes, 481, 111).unwrap();
        assert_eq!(parsed.files.len(), 1);
    }

    #[tokio::test]
    async fn wiremock_401_falls_back_to_broker_token() {
        let raw = synthetic_manifest(481, 111);
        let zipped = zip_wrap(&raw, "481_111.manifest");
        let server = MockServer::start().await;
        // Mount the token-gated 200 first, then the bare 401 (wiremock 0.6
        // uses the first matching mock; the bare request fails the token
        // mock's query matcher and falls through to the 401).
        Mock::given(method("GET"))
            .and(path_regex("^/depot/481/manifest/111/5/999$"))
            .and(query_param("__token__", "tok123"))
            .respond_with(ResponseTemplate::new(200).set_body_bytes(zipped.clone()))
            .mount(&server)
            .await;
        Mock::given(method("GET"))
            .and(path_regex("^/depot/481/manifest/111/5/999$"))
            .respond_with(ResponseTemplate::new(401))
            .mount(&server)
            .await;
        let explicit = Server::parse_explicit(&format!("http://{}", server.address())).unwrap();
        let broker = CountingBroker {
            calls: AtomicUsize::new(0),
        };
        let client = reqwest::Client::new();
        let cancel = CancellationToken::new();
        let bytes = download_manifest_bytes(
            &client,
            &[explicit],
            481,
            111,
            999,
            480,
            Some(&broker),
            &cancel,
        )
        .await
        .unwrap();
        assert_eq!(bytes, zipped);
        assert_eq!(broker.calls.load(Ordering::SeqCst), 1);
    }
}
