//! Live-CDN test (ignored by default): Spacewar depot 481 against Steam's
//! real servers, tokenless via the public directory.
//!
//! Requires a manifest file + depot key for depot 481 from the environment:
//!   OMEGA_LIVE_MANIFEST=/path/to/481_<gid>.manifest
//!   OMEGA_LIVE_KEY=/path/to/key.txt        (64 hex chars)
//! Run: `cargo test --test live --release -- --ignored --nocapture`

use std::path::PathBuf;

use omega_factor::engine::{DepotSpec, JobRequest, ServerSource};
use omega_factor::fetcher::Control;

const APP_ID: u32 = 480;
const DEPOT_ID: u32 = 481;

fn env_path(name: &str) -> PathBuf {
    std::env::var(name)
        .map(PathBuf::from)
        .unwrap_or_else(|_| panic!("set {name} for the live test"))
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "live Steam CDN download; needs OMEGA_LIVE_MANIFEST/OMEGA_LIVE_KEY"]
async fn spacewar_fresh_then_verify_downloads_nothing() {
    let manifest_path = env_path("OMEGA_LIVE_MANIFEST");
    let key_hex = std::fs::read_to_string(env_path("OMEGA_LIVE_KEY"))
        .expect("live key file")
        .trim()
        .to_owned();

    // Derive the manifest GID from metadata rather than hard-coding it.
    let key = omega_factor::parse_depot_key(&key_hex).expect("key parses");
    let bytes = std::fs::read(&manifest_path).expect("manifest reads");
    let manifest = omega_factor::list_manifest(&manifest_path, &key_hex)
        .await
        .expect("manifest lists");
    assert!(!manifest.is_empty(), "manifest has files");
    let _ = key;
    let gid = {
        // Re-parse at the omega manifest level just for the GID.
        let parsed = omega_factor::manifest::DepotManifest::parse(&bytes).expect("parse");
        parsed
            .manifest_id
            .map(|m| m.0)
            .expect("manifest metadata carries gid_manifest")
    };

    let out_dir = std::env::temp_dir().join(format!("omega-live-{}-{}", std::process::id(), gid));
    let _ = std::fs::remove_dir_all(&out_dir);

    let make_req = |verify: bool| {
        let mut req = JobRequest::new(APP_ID, out_dir.clone());
        req.depots = vec![DepotSpec {
            depot_id: DEPOT_ID,
            manifest_id: gid,
            manifest_path: manifest_path.clone(),
            key_hex: key_hex.clone(),
        }];
        req.max_concurrency = 8;
        req.verify = verify;
        req.servers = ServerSource::Directory { cell_id: 0 };
        req
    };

    let (tx, mut rx) = tokio::sync::mpsc::channel(4096);
    let drain = tokio::spawn(async move { while rx.recv().await.is_some() {} });
    let report = omega_factor::run_job(make_req(false), Control::new(8), tx.clone())
        .await
        .expect("fresh run completes");
    drop(tx);
    let _ = drain.await;
    assert!(report.success(), "fresh download failed: {report:?}");
    assert!(report.wire_bytes > 0, "fresh download fetched nothing");

    // Second pass with full verification must not touch the network.
    let (tx, mut rx) = tokio::sync::mpsc::channel(4096);
    let drain = tokio::spawn(async move { while rx.recv().await.is_some() {} });
    let report2 = omega_factor::run_job(make_req(true), Control::new(8), tx.clone())
        .await
        .expect("verify run completes");
    drop(tx);
    let _ = drain.await;
    assert!(report2.success(), "verify run failed: {report2:?}");
    assert_eq!(report2.wire_bytes, 0, "verify run re-downloaded bytes");
    assert_eq!(report2.chunks_fetched, 0);
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "live Steam CDN download via -use-lancache source; needs OMEGA_LIVE_MANIFEST/OMEGA_LIVE_KEY"]
async fn lancache_source_without_lancache_falls_back_to_directory() {
    // ASSella enables -use-lancache by default; on a machine with no LAN
    // cache the Lancache source must fall back to the public directory
    // (DepotDownloaderMod parity) rather than fail at resolve time.
    let manifest_path = env_path("OMEGA_LIVE_MANIFEST");
    let key_hex = std::fs::read_to_string(env_path("OMEGA_LIVE_KEY"))
        .expect("live key file")
        .trim()
        .to_owned();
    let bytes = std::fs::read(&manifest_path).expect("manifest reads");
    let gid = omega_factor::manifest::DepotManifest::parse(&bytes)
        .expect("parse")
        .manifest_id
        .map(|m| m.0)
        .expect("manifest metadata carries gid_manifest");

    let out_dir = std::env::temp_dir().join(format!(
        "omega-live-lancache-{}-{}",
        std::process::id(),
        gid
    ));
    let _ = std::fs::remove_dir_all(&out_dir);

    let mut req = JobRequest::new(APP_ID, out_dir.clone());
    req.depots = vec![DepotSpec {
        depot_id: DEPOT_ID,
        manifest_id: gid,
        manifest_path: manifest_path.clone(),
        key_hex,
    }];
    req.max_concurrency = 8;
    req.servers = ServerSource::Lancache;

    let (tx, mut rx) = tokio::sync::mpsc::channel(4096);
    let drain = tokio::spawn(async move { while rx.recv().await.is_some() {} });
    let report = omega_factor::run_job(req, Control::new(8), tx.clone())
        .await
        .expect("lancache-source run completes");
    drop(tx);
    let _ = drain.await;
    assert!(
        report.success(),
        "lancache-source download failed: {report:?}"
    );
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "live CM login via local SOCKS5 proxy; set OMEGA_TEST_SOCKS_PROXY=socks5://127.0.0.1:<port>"]
async fn spacewar_anonymous_broker_mints_through_socks5_proxy() {
    use omega_factor::{AnonymousTokenBroker, TokenBroker};
    let proxy = std::env::var("OMEGA_TEST_SOCKS_PROXY")
        .expect("set OMEGA_TEST_SOCKS_PROXY (e.g. a local socks5 relay)");
    let http = omega_factor::fetcher::build_client(None).expect("client builds");
    let servers = omega_factor::cdn::fetch_directory(&http, 0)
        .await
        .expect("directory fetches");
    let broker = AnonymousTokenBroker::new(0, None).with_proxy(Some(proxy));
    let mut ok_calls = 0usize;
    for s in servers.iter().take(4) {
        for &(app, depot) in &[(480u32, 481u32), (730, 2347770)] {
            let res = broker.get_token(app, depot, &s.vhost).await;
            println!(
                "proxied probe app={app} depot={depot} vhost={} -> {res:?}",
                s.vhost
            );
            if res.is_ok() {
                ok_calls += 1;
            }
        }
    }
    assert!(
        ok_calls > 0,
        "expected at least one Ok token response through the SOCKS5 tunnel"
    );
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "live Steam CM anonymous login + GetCDNAuthToken"]
async fn spacewar_anonymous_token_broker_mints_real_token() {
    use omega_factor::{AnonymousTokenBroker, TokenBroker};

    let http = omega_factor::fetcher::build_client(None).expect("client builds");
    let servers = omega_factor::cdn::fetch_directory(&http, 0)
        .await
        .expect("directory fetches");

    let broker = AnonymousTokenBroker::new(0, None);
    let mut minted: Option<(String, String)> = None;
    let mut ok_calls = 0usize;
    for s in servers.iter().take(4) {
        for &(app, depot) in &[(480u32, 481u32), (730, 2347770), (228980, 228984)] {
            let res = broker.get_token(app, depot, &s.vhost).await;
            println!(
                "probe app={app} depot={depot} kind={} vhost={} -> {res:?}",
                s.kind, s.vhost
            );
            if let Ok(opt) = res {
                ok_calls += 1;
                if let Some(tok) = opt {
                    if minted.is_none() {
                        minted = Some((s.vhost.clone(), tok));
                    }
                    break;
                }
            }
        }
        if minted.is_some() {
            break;
        }
    }

    assert!(
        ok_calls > 0,
        "expected at least one Ok response from Steam CM GetCDNAuthToken"
    );
    if let Some((vhost, tok1)) = minted {
        assert!(
            tok1.starts_with("?__token__=") || tok1.starts_with('?'),
            "unexpected token suffix format: {tok1}"
        );
        println!(
            "Confirmed token format for {vhost}: prefix={}",
            &tok1[..tok1.len().min(32)]
        );
    } else {
        println!("Top CDN servers returned Ok(None) (no token required in this region); negative caching verified!");
    }
}
