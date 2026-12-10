//! Optional Steam CM session layer for CDN auth-token minting.
//!
//! Tokenless CDN servers do not hit this module at all. When a server returns
//! `401`/`403`, [`SmartFetcher`] consults a [`TokenBroker`] (if enabled and not
//! disabled by `-proxy` stealth rules) to lazily open one anonymous CM
//! session, mint a `(depot, host)` CDN token, cache it until near expiry, and
//! retry the host once.

use std::collections::HashMap;
use std::future::Future;
use std::pin::Pin;
use std::time::{Duration, SystemTime};

use steamroom::client::{LoggedIn, SteamClient};
use steamroom::depot::{AppId, DepotId};
use steamroom::error::{ConnectionError, Error as SteamError};
use steamroom_client::login::LoginBuilder;
use tokio::sync::Mutex;

pub type TokenFuture<'a> =
    Pin<Box<dyn Future<Output = std::result::Result<Option<String>, String>> + Send + 'a>>;

/// Pluggable CDN auth-token provider.
pub trait TokenBroker: Send + Sync {
    fn get_token(&self, app_id: u32, depot_id: u32, host: &str) -> TokenFuture<'_>;
}

#[derive(Clone, Debug)]
struct CachedToken {
    token_suffix: Option<String>,
    expires_at: Option<SystemTime>,
}

impl CachedToken {
    fn is_valid(&self) -> bool {
        match self.expires_at {
            Some(exp) => SystemTime::now() + Duration::from_secs(60) < exp,
            None => true,
        }
    }
}

/// Normalize a Steam CDN token string into a URL query suffix (`?__token__=...`).
pub fn normalize_token_suffix(raw: &str) -> String {
    let t = raw.trim();
    if t.is_empty() {
        return String::new();
    }
    if t.starts_with('?') {
        t.to_owned()
    } else {
        format!("?{t}")
    }
}

/// Lazy, single-flight anonymous CM token broker backed by `steamroom`.
///
/// Serializes CM RPC calls under a single `Mutex` because `steamroom`'s
/// `call_service_method` drives `recv_raw()` directly without a background
/// demultiplexer task.
pub struct AnonymousTokenBroker {
    cell_id: u32,
    login_id: Option<u32>,
    client: Mutex<Option<SteamClient<LoggedIn>>>,
    cache: Mutex<HashMap<(u32, String), CachedToken>>,
}

impl AnonymousTokenBroker {
    pub fn new(cell_id: u32, login_id: Option<u32>) -> Self {
        Self {
            cell_id,
            login_id,
            client: Mutex::new(None),
            cache: Mutex::new(HashMap::new()),
        }
    }

    async fn connect_anonymous(&self) -> std::result::Result<SteamClient<LoggedIn>, String> {
        let mut builder = LoginBuilder::new().cell_id(self.cell_id);
        if let Some(lid) = self.login_id {
            builder = builder.login_id(lid);
        }
        // Bounded: callers hold the single-flight client lock across this
        // call, so an unbounded login stall would wedge every token waiter.
        tokio::time::timeout(Duration::from_secs(30), builder.anonymous().login())
            .await
            .map_err(|_| "anonymous CM login timed out".to_owned())?
            .map_err(|e| format!("anonymous CM login failed: {e}"))
    }

    /// Cache a negative answer (`None`) briefly: Steam answered cleanly but
    /// issued no token for this `(depot, host)` (tokenless region/depot, or
    /// a SteamCache `Fail`). Re-asking per chunk would be an RPC per chunk.
    async fn remember_negative(&self, cache_key: (u32, String)) {
        self.cache.lock().await.insert(
            cache_key,
            CachedToken {
                token_suffix: None,
                expires_at: Some(SystemTime::now() + Duration::from_secs(180)),
            },
        );
    }
}

impl TokenBroker for AnonymousTokenBroker {
    fn get_token(&self, app_id: u32, depot_id: u32, host: &str) -> TokenFuture<'_> {
        let host_owned = host.to_owned();
        Box::pin(async move {
            let cache_key = (depot_id, host_owned.clone());
            {
                let cache = self.cache.lock().await;
                if let Some(entry) = cache.get(&cache_key) {
                    if entry.is_valid() {
                        return Ok(entry.token_suffix.clone());
                    }
                }
            }

            let mut client_guard = self.client.lock().await;
            // Re-check cache after acquiring the single-flight lock.
            {
                let cache = self.cache.lock().await;
                if let Some(entry) = cache.get(&cache_key) {
                    if entry.is_valid() {
                        return Ok(entry.token_suffix.clone());
                    }
                }
            }

            if client_guard.is_none() {
                *client_guard = Some(self.connect_anonymous().await?);
            }

            let res = {
                let c = client_guard.as_ref().expect("just connected");
                tokio::time::timeout(
                    Duration::from_secs(15),
                    c.get_cdn_auth_token(AppId(app_id), DepotId(depot_id), &host_owned),
                )
                .await
            };

            let auth = match res {
                Ok(Ok(tok)) => tok,
                Ok(Err(SteamError::Connection(ConnectionError::ServiceMethodFailed(_)))) => {
                    // Steam answered cleanly over a healthy socket (e.g. SteamCache
                    // hosts or unowned depots don't issue tokens). Cache negative
                    // briefly and return None instead of reconnecting.
                    self.remember_negative(cache_key).await;
                    return Ok(None);
                }
                Ok(Err(_)) | Err(_) => {
                    // Drop potentially dead socket and try one fresh reconnect.
                    *client_guard = Some(self.connect_anonymous().await?);
                    let c = client_guard.as_ref().expect("reconnected");
                    match tokio::time::timeout(
                        Duration::from_secs(15),
                        c.get_cdn_auth_token(AppId(app_id), DepotId(depot_id), &host_owned),
                    )
                    .await
                    {
                        Ok(Ok(tok)) => tok,
                        Ok(Err(SteamError::Connection(ConnectionError::ServiceMethodFailed(
                            _,
                        )))) => {
                            self.remember_negative(cache_key).await;
                            return Ok(None);
                        }
                        Ok(Err(e)) => return Err(format!("CM get_cdn_auth_token failed: {e}")),
                        Err(_) => return Err("CM get_cdn_auth_token timed out".to_owned()),
                    }
                }
            };

            let raw_tok = auth.token.unwrap_or_default();
            let suffix = normalize_token_suffix(&raw_tok);
            // Real responses carry an expiry; if one is ever omitted, fall
            // back to a bounded TTL instead of caching the token forever
            // (a stale token self-heals via one 403 + remint, but bounded
            // is strictly better).
            let expires_at = auth
                .expiration_time
                .map(|ts| SystemTime::UNIX_EPOCH + Duration::from_secs(ts as u64))
                .or_else(|| Some(SystemTime::now() + Duration::from_secs(300)));

            if suffix.is_empty() {
                self.remember_negative(cache_key).await;
                return Ok(None);
            }

            self.cache.lock().await.insert(
                cache_key,
                CachedToken {
                    token_suffix: Some(suffix.clone()),
                    expires_at,
                },
            );
            Ok(Some(suffix))
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn normalizes_token_suffix() {
        assert_eq!(normalize_token_suffix("?__token__=abc"), "?__token__=abc");
        assert_eq!(normalize_token_suffix("__token__=abc"), "?__token__=abc");
        assert_eq!(normalize_token_suffix("  "), "");
    }
}
