//! Regression tests for PARITY_AUDIT finding 8 (anonymous-auth recovery):
//! a temporary token-broker failure must not become a sticky
//! `AuthRequired`, must preserve the original broker diagnostic, and an
//! immediate subsequent fetch must retry the broker.
//!
//! Ranked hypotheses this file was written against (before the fix):
//! 1. `fetcher.rs` discarded broker `Err`/timeout results and fell through
//!    to `report_failure(auth_required = true)`, leaving a 180s auth mark,
//!    so the next fetch hit `Pick::AllAuthRequired` before ever consulting
//!    the broker again (broker calls stuck at 1).
//! 2. The generic `AllAuthRequired` message discarded both the HTTP 403
//!    (`last_message`) and the broker error string.
//! 3. `session.rs` mapped every `ServiceMethodFailed` EResult (including
//!    transient Busy/Timeout/ServiceUnavailable/NotLoggedOn) to a cached
//!    definitive-negative `Ok(None)`.
//!
//! These tests exercise the public `SmartFetcher` API against a loopback
//! (wiremock) CDN: 403 without a token, 200 with the minted token.

use std::collections::HashMap;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;

use omega_factor::cdn::Server;
use omega_factor::fetcher::{build_client, Control, FetchError, SmartFetcher};
use omega_factor::session::{TokenBroker, TokenFuture};
use omega_factor::types::{ChunkId, DepotId};
use wiremock::matchers::{method, path_regex, query_param};
use wiremock::{Mock, MockServer, ResponseTemplate};

const APP_ID: u32 = 480;
const DEPOT_ID: u32 = 731;
const BODY: &[u8] = b"authenticated-chunk-bytes";

/// Fails once with a temporary CM error, then mints a token.
struct FailOnceBroker {
    calls: Arc<AtomicUsize>,
}

impl TokenBroker for FailOnceBroker {
    fn get_token(&self, _app_id: u32, _depot_id: u32, _host: &str) -> TokenFuture<'_> {
        let call = self.calls.fetch_add(1, Ordering::SeqCst) + 1;
        Box::pin(async move {
            if call == 1 {
                Err("temporary CM outage marker-xyz".to_owned())
            } else {
                Ok(Some("?__token__=minted123".to_owned()))
            }
        })
    }
}

/// Definitive negative: Steam cleanly answers "no token for this host".
struct NegativeBroker {
    calls: Arc<AtomicUsize>,
}

impl TokenBroker for NegativeBroker {
    fn get_token(&self, _app_id: u32, _depot_id: u32, _host: &str) -> TokenFuture<'_> {
        self.calls.fetch_add(1, Ordering::SeqCst);
        Box::pin(async move { Ok(None) })
    }
}

async fn token_gated_server() -> MockServer {
    let server = MockServer::start().await;
    // With the minted token: 200.
    Mock::given(method("GET"))
        .and(path_regex(format!("/depot/{DEPOT_ID}/chunk/.*")))
        .and(query_param("__token__", "minted123"))
        .respond_with(ResponseTemplate::new(200).set_body_bytes(BODY))
        .mount(&server)
        .await;
    // Without it: 403.
    Mock::given(method("GET"))
        .and(path_regex(format!("/depot/{DEPOT_ID}/chunk/.*")))
        .respond_with(ResponseTemplate::new(403))
        .with_priority(10)
        .mount(&server)
        .await;
    server
}

/// Like `token_gated_server`, but the 403 carries `Retry-After: <secs>`.
async fn token_gated_server_with_retry_after(secs: &str) -> MockServer {
    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .and(path_regex(format!("/depot/{DEPOT_ID}/chunk/.*")))
        .and(query_param("__token__", "minted123"))
        .respond_with(ResponseTemplate::new(200).set_body_bytes(BODY))
        .mount(&server)
        .await;
    Mock::given(method("GET"))
        .and(path_regex(format!("/depot/{DEPOT_ID}/chunk/.*")))
        .respond_with(ResponseTemplate::new(403).insert_header("Retry-After", secs))
        .with_priority(10)
        .mount(&server)
        .await;
    server
}

fn fetcher_for(server: &MockServer, broker: Arc<dyn TokenBroker>) -> SmartFetcher {
    SmartFetcher::new_configured(
        build_client(None).unwrap(),
        vec![Server::parse_explicit(&format!("http://{}", server.address())).unwrap()],
        APP_ID,
        Control::new(2),
        HashMap::new(),
        Some(broker),
        false,
    )
}

#[tokio::test(flavor = "multi_thread")]
async fn transient_broker_failure_is_not_sticky_and_next_fetch_retries_broker() {
    let server = token_gated_server().await;
    let calls = Arc::new(AtomicUsize::new(0));
    let broker: Arc<dyn TokenBroker> = Arc::new(FailOnceBroker {
        calls: calls.clone(),
    });
    let fetcher = fetcher_for(&server, broker);
    let chunk = ChunkId([7u8; 20]);

    // First fetch: broker fails transiently. The error must be Transient
    // (not AuthRequired) and must preserve the broker diagnostic.
    let first = fetcher.fetch_chunk_ex(DepotId(DEPOT_ID), &chunk).await;
    match &first {
        Err(FetchError::Transient(message)) => {
            assert!(
                message.contains("marker-xyz"),
                "transient error must preserve the broker diagnostic, got: {message}"
            );
            assert!(
                message.contains("403"),
                "transient error should keep the HTTP context, got: {message}"
            );
        }
        other => panic!("expected Transient preserving broker diagnostic, got {other:?}"),
    }
    // Bounded within one fetch: exactly one broker attempt for this host.
    assert_eq!(
        calls.load(Ordering::SeqCst),
        1,
        "broker must be attempted exactly once during the first fetch"
    );

    // Immediate second fetch on the same fetcher: must retry the broker
    // (no sticky auth mark), mint a token, and succeed.
    let second = fetcher
        .fetch_chunk_ex(DepotId(DEPOT_ID), &chunk)
        .await
        .expect("immediate second fetch should retry the broker and succeed");
    assert_eq!(&second[..], BODY);
    assert_eq!(
        calls.load(Ordering::SeqCst),
        2,
        "second fetch must consult the broker again"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn definitive_negative_broker_answer_remains_auth_required() {
    let server = token_gated_server().await;
    let calls = Arc::new(AtomicUsize::new(0));
    let broker: Arc<dyn TokenBroker> = Arc::new(NegativeBroker {
        calls: calls.clone(),
    });
    let fetcher = fetcher_for(&server, broker);
    let chunk = ChunkId([9u8; 20]);

    let first = fetcher.fetch_chunk_ex(DepotId(DEPOT_ID), &chunk).await;
    match &first {
        Err(FetchError::AuthRequired(message)) => {
            assert!(
                message.contains("all CDN servers require an auth token"),
                "definitive negative must remain AuthRequired, got: {message}"
            );
            assert!(
                message.contains("403"),
                "AuthRequired should preserve the HTTP diagnostic, got: {message}"
            );
        }
        other => panic!("expected AuthRequired for a definitive negative, got {other:?}"),
    }
    assert_eq!(calls.load(Ordering::SeqCst), 1);

    // The definitive-negative auth mark is expected to stick within its TTL:
    // a second immediate fetch stays AuthRequired without re-asking.
    let second = fetcher.fetch_chunk_ex(DepotId(DEPOT_ID), &chunk).await;
    assert!(
        matches!(second, Err(FetchError::AuthRequired(_))),
        "definitive negative should remain AuthRequired, got {second:?}"
    );
    assert_eq!(
        calls.load(Ordering::SeqCst),
        1,
        "definitive negative must not re-ask the broker within the auth-mark TTL"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn transient_broker_failure_preserves_cdn_retry_after_cooldown() {
    // Regression: the transient-broker path must not override an explicit
    // CDN Retry-After with a zero cooldown. The host stays un-marked for
    // auth (next fetch still retries the broker), but the CDN's backoff
    // is honored in between.
    let server = token_gated_server_with_retry_after("1").await;
    let calls = Arc::new(AtomicUsize::new(0));
    let broker: Arc<dyn TokenBroker> = Arc::new(FailOnceBroker {
        calls: calls.clone(),
    });
    let fetcher = fetcher_for(&server, broker);
    let chunk = ChunkId([11u8; 20]);

    let started = std::time::Instant::now();
    let first = fetcher.fetch_chunk_ex(DepotId(DEPOT_ID), &chunk).await;
    let elapsed = started.elapsed();
    match &first {
        Err(FetchError::Transient(message)) => {
            assert!(
                message.contains("marker-xyz"),
                "transient error must preserve the broker diagnostic, got: {message}"
            );
        }
        other => panic!("expected Transient preserving broker diagnostic, got {other:?}"),
    }
    // With Retry-After: 1 honored, the fetch loop waits out the cooldown
    // between attempts (3 attempts => ~2s of waits). A zero-cooldown
    // override would finish in a few hundred ms of pause sleeps only.
    assert!(
        elapsed >= std::time::Duration::from_millis(1500),
        "Retry-After cooldown was not honored; first fetch took only {elapsed:?}"
    );
    assert_eq!(
        calls.load(Ordering::SeqCst),
        1,
        "broker must be attempted exactly once during the first fetch"
    );

    // No auth-mark (the failure was transient), but the CDN cooldown from
    // the final 403 is still active.
    let stats = fetcher.server_stats().await;
    assert_eq!(stats.len(), 1);
    assert!(
        stats[0].auth_depots.is_empty(),
        "transient broker failure must not auth-mark the host: {:?}",
        stats[0]
    );
    assert!(
        stats[0].cooldown_secs > 0.4,
        "explicit CDN Retry-After cooldown should still be active: {:?}",
        stats[0]
    );

    // Next fetch waits out the remainder of the cooldown, then retries
    // the broker and succeeds.
    let second = fetcher
        .fetch_chunk_ex(DepotId(DEPOT_ID), &chunk)
        .await
        .expect("second fetch should retry the broker after the cooldown and succeed");
    assert_eq!(&second[..], BODY);
    assert_eq!(
        calls.load(Ordering::SeqCst),
        2,
        "second fetch must consult the broker again"
    );
}
