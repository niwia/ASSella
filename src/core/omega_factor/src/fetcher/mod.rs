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

use std::collections::HashMap;
use std::future::Future;
use std::pin::Pin;
use std::sync::Arc;
use std::time::Duration;

use crate::cdn::{HostHint, Server};
use crate::error::OmegaError;
use crate::session::{TokenBroker, CONFIG_ERROR_PREFIX};

mod control;

pub use control::{Control, Permit};

mod aimd;

pub use aimd::spawn_aimd_controller;

mod pool;

pub use pool::{Lease, Pool, ServerStats};

mod smart_fetcher;

pub use smart_fetcher::SmartFetcher;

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

/// Default ceiling for one chunk's on-wire body when the manifest carries
/// no compressed size. Real Steam chunks are ~1 MiB; 64 MiB is generous
/// headroom that still stops a rogue endpoint from OOMing the worker.
pub const DEFAULT_MAX_CHUNK_WIRE_BYTES: usize = 64 * 1024 * 1024;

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
        .pool_max_idle_per_host(8)
        .pool_idle_timeout(Duration::from_secs(30))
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

#[cfg(test)]
mod tests {
    use super::*;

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
