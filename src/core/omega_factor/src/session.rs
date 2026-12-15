//! Optional Steam CM session layer for CDN auth-token minting.
//!
//! Tokenless CDN servers do not hit this module at all. When a server returns
//! `401`/`403`, [`SmartFetcher`] consults a [`TokenBroker`] to lazily open one
//! anonymous CM session, mint a `(depot, host)` CDN token, cache it until near
//! expiry, and retry the host once. When a proxy is configured, the CM
//! connection itself is tunneled through it (SOCKS5 / HTTP CONNECT, then
//! TLS + WebSocket inside the tunnel — modern Steam CM is WebSocket-only).

use std::collections::{HashMap, HashSet};
use std::future::Future;
use std::pin::Pin;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::time::{Duration, Instant, SystemTime};

use bytes::Bytes;
use futures_util::{SinkExt, StreamExt};
use serde::Deserialize;
use steamroom::client::{LoggedIn, SteamClient};
use steamroom::connection::{CmServer, CmServerAddr, Protocol};
use steamroom::depot::{AppId, DepotId};
use steamroom::enums::EResultError;
use steamroom::error::{ConnectionError, Error as SteamError};
use steamroom::transport::tcp::TcpTransport;
use steamroom::transport::websocket::WebSocketTransport;
use steamroom::transport::Transport;
use steamroom_client::login::PreparedLoginBuilder;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::TcpStream;
use tokio::sync::{Mutex, MutexGuard};
use tokio_tungstenite::tungstenite::Message;
use tokio_util::sync::CancellationToken;

pub type TokenFuture<'a> =
    Pin<Box<dyn Future<Output = std::result::Result<Option<String>, String>> + Send + 'a>>;

/// Prefix on [`TokenBroker`] error strings indicating a permanent proxy/CM
/// configuration limitation (never retry as transient auth/network).
pub const CONFIG_ERROR_PREFIX: &str = "config_error: ";

/// True when a broker error represents an unrecoverable configuration or
/// unsupported proxy capability rather than a transient outage or denial.
pub fn is_config_broker_error(msg: &str) -> bool {
    msg.starts_with(CONFIG_ERROR_PREFIX)
        || msg.contains("https:// proxies are not supported")
        || msg.contains("unsupported proxy scheme")
}

/// Pluggable CDN auth-token provider.
pub trait TokenBroker: Send + Sync {
    fn get_token(&self, app_id: u32, depot_id: u32, host: &str) -> TokenFuture<'_>;

    /// Notify the broker that `rejected_suffix` was rejected (HTTP 401/403)
    /// before its advertised expiry and request a replacement token.
    /// Default delegates to `get_token` for compatibility with external mocks.
    fn refresh_token(
        &self,
        app_id: u32,
        depot_id: u32,
        host: &str,
        _rejected_suffix: &str,
    ) -> TokenFuture<'_> {
        self.get_token(app_id, depot_id, host)
    }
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

/// How the broker must treat a `ServiceMethodFailed` EResult from
/// `get_cdn_auth_token`. The `TokenBroker` contract encodes this split as
/// `Ok(None)` (definitive negative — the fetcher may auth-mark the host)
/// versus `Err(..)` (transient — the fetcher must not, and the next fetch
/// retries the broker).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum ServiceFailureClass {
    /// Steam answered cleanly over a healthy session and issued no token
    /// for this `(depot, host)` (tokenless region/depot, SteamCache `Fail`,
    /// wrong depot). Safe to cache as a brief negative.
    DefinitiveNegative,
    /// The CM service/session is momentarily unable to answer (Busy,
    /// Timeout, ServiceUnavailable, rate-limited, unknown codes, ...).
    /// Must surface as `Err(..)` with the code preserved — never cached
    /// as a negative, or a temporary CM outage looks like a permanent
    /// auth denial for the negative-cache TTL.
    Transient,
    /// The session itself is dead or replaced (NotLoggedOn & friends):
    /// drop the client so the next token request reconnects, and surface
    /// as `Err(..)`.
    InvalidSession,
}

fn classify_service_failure(code: EResultError) -> ServiceFailureClass {
    match code {
        EResultError::Fail
        | EResultError::AccessDenied
        | EResultError::InsufficientPrivilege
        | EResultError::InvalidParam
        | EResultError::FileNotFound => ServiceFailureClass::DefinitiveNegative,
        EResultError::NotLoggedOn
        | EResultError::LogonSessionReplaced
        | EResultError::LoggedInElsewhere
        | EResultError::InvalidState
        | EResultError::EncryptionFailure => ServiceFailureClass::InvalidSession,
        // Busy, Timeout, ServiceUnavailable, NoConnection, LimitExceeded,
        // RateLimitExceeded, Pending, DuplicateRequest, and anything
        // unrecognized: an unknown code must not be misreported as a
        // clean negative, so it stays transient with its code preserved.
        _ => ServiceFailureClass::Transient,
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

// ---------------------------------------------------------------------------
// Proxy tunneling for CM connections (SOCKS5 + HTTP CONNECT)
//
// steamroom's transports connect directly; to route the CM session through
// a proxy (e.g. ASSella's local stealth SOCKS endpoint) we establish a
// tunnel to the CM server first, then drive steamroom's BYO-client path
// (connect → encrypt → prepare → PreparedLoginBuilder) over a custom
// Transport wrapping the tunneled TcpStream.
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct ProxyAddr {
    pub(crate) scheme: String,
    pub(crate) socks: bool,
    pub(crate) host: String,
    pub(crate) port: u16,
    pub(crate) user: Option<String>,
    pub(crate) pass: Option<String>,
}

fn percent_decode(s: &str) -> String {
    let bytes = s.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'%' && i + 2 < bytes.len() {
            let hex = std::str::from_utf8(&bytes[i + 1..i + 3]).unwrap_or("");
            if let Ok(v) = u8::from_str_radix(hex, 16) {
                out.push(v);
                i += 3;
                continue;
            }
        }
        out.push(bytes[i]);
        i += 1;
    }
    String::from_utf8_lossy(&out).into_owned()
}

/// Canonical proxy URL validator/parser shared across CDN HTTP and CM tunnel
/// callers (`reqwest::Url`). Never echoes the URL or embedded credentials in
/// error strings. Does not silently downgrade `https://` proxies to `http://`.
pub(crate) fn validate_proxy_url(raw: &str, for_cm: bool) -> Result<ProxyAddr, String> {
    let trimmed = raw.trim();
    if trimmed.is_empty() || trimmed.chars().any(|c| c.is_control() || c.is_whitespace()) {
        return Err(format!("{CONFIG_ERROR_PREFIX}invalid proxy URL"));
    }
    if !trimmed.contains("://") {
        return Err(format!("{CONFIG_ERROR_PREFIX}proxy URL missing scheme"));
    }
    let parsed = reqwest::Url::parse(trimmed)
        .map_err(|_| format!("{CONFIG_ERROR_PREFIX}invalid proxy URL"))?;
    let scheme = parsed.scheme().to_ascii_lowercase();
    let (socks, default_port) = match scheme.as_str() {
        "socks5" | "socks5h" => (true, 1080u16),
        "http" => (false, 80u16),
        "https" => {
            if for_cm {
                return Err(format!(
                    "{CONFIG_ERROR_PREFIX}https:// proxies are not supported for CM tunneling (use socks5h:// or http://)"
                ));
            }
            (false, 443u16)
        }
        other => {
            return Err(format!(
                "{CONFIG_ERROR_PREFIX}unsupported proxy scheme '{other}'"
            ))
        }
    };
    if !matches!(parsed.path(), "" | "/") || parsed.query().is_some() || parsed.fragment().is_some()
    {
        return Err(format!(
            "{CONFIG_ERROR_PREFIX}proxy URL must not include a path, query, or fragment"
        ));
    }
    if parsed.port() == Some(0) {
        return Err(format!("{CONFIG_ERROR_PREFIX}invalid proxy port 0"));
    }
    let port = parsed.port().unwrap_or(default_port);
    let host = match parsed.host_str() {
        Some(h) if !h.is_empty() => h
            .strip_prefix('[')
            .and_then(|s| s.strip_suffix(']'))
            .unwrap_or(h)
            .to_owned(),
        _ => return Err(format!("{CONFIG_ERROR_PREFIX}empty proxy host")),
    };
    let (user, pass) = if parsed.username().is_empty() && parsed.password().is_none() {
        (None, None)
    } else {
        (
            Some(percent_decode(parsed.username())),
            parsed.password().map(percent_decode),
        )
    };
    if user.as_ref().is_some_and(|u| u.len() > 255) || pass.as_ref().is_some_and(|p| p.len() > 255)
    {
        return Err(format!(
            "{CONFIG_ERROR_PREFIX}proxy credentials exceed 255 bytes"
        ));
    }
    Ok(ProxyAddr {
        scheme,
        socks,
        host,
        port,
        user,
        pass,
    })
}

fn parse_proxy_url(url: &str) -> Result<ProxyAddr, String> {
    validate_proxy_url(url, true)
}

/// Open a TCP tunnel through `proxy_url` to `target_host:target_port`.
/// SOCKS5 always uses the domain-name address form (proxy resolves DNS,
/// matching `socks5h://` semantics). HTTP uses CONNECT.
pub async fn tunnel_connect(
    proxy_url: &str,
    target_host: &str,
    target_port: u16,
) -> Result<TcpStream, String> {
    let proxy = parse_proxy_url(proxy_url)?;
    let mut stream = tokio::time::timeout(
        Duration::from_secs(10),
        TcpStream::connect((proxy.host.as_str(), proxy.port)),
    )
    .await
    .map_err(|_| format!("proxy connect timed out: {}", proxy.host))?
    .map_err(|e| format!("proxy connect failed: {e}"))?;

    if proxy.socks {
        socks5_connect(&mut stream, &proxy, target_host, target_port).await?;
    } else {
        http_connect(&mut stream, &proxy, target_host, target_port).await?;
    }
    Ok(stream)
}

async fn socks5_connect(
    stream: &mut TcpStream,
    proxy: &ProxyAddr,
    target_host: &str,
    target_port: u16,
) -> Result<(), String> {
    let methods: &[u8] = if proxy.user.is_some() {
        &[5, 2, 0, 2]
    } else {
        &[5, 1, 0]
    };
    stream
        .write_all(methods)
        .await
        .map_err(|e| format!("socks5 greeting: {e}"))?;
    let mut resp = [0u8; 2];
    stream
        .read_exact(&mut resp)
        .await
        .map_err(|e| format!("socks5 greeting reply: {e}"))?;
    if resp[0] != 5 {
        return Err("socks5: bad greeting version".into());
    }
    match resp[1] {
        0 => {}
        2 => {
            let user = proxy.user.as_deref().unwrap_or("");
            let pass = proxy.pass.as_deref().unwrap_or("");
            let mut auth = vec![1u8, user.len() as u8];
            auth.extend_from_slice(user.as_bytes());
            auth.push(pass.len() as u8);
            auth.extend_from_slice(pass.as_bytes());
            stream
                .write_all(&auth)
                .await
                .map_err(|e| format!("socks5 auth: {e}"))?;
            let mut arep = [0u8; 2];
            stream
                .read_exact(&mut arep)
                .await
                .map_err(|e| format!("socks5 auth reply: {e}"))?;
            if arep[1] != 0 {
                return Err("socks5: authentication failed".into());
            }
        }
        other => return Err(format!("socks5: unsupported auth method {other}")),
    }
    let host_bytes = target_host.as_bytes();
    if host_bytes.len() > 255 {
        return Err("socks5: target hostname too long".into());
    }
    let mut req = vec![5u8, 1, 0, 3, host_bytes.len() as u8];
    req.extend_from_slice(host_bytes);
    req.extend_from_slice(&target_port.to_be_bytes());
    stream
        .write_all(&req)
        .await
        .map_err(|e| format!("socks5 connect: {e}"))?;
    let mut head = [0u8; 4];
    stream
        .read_exact(&mut head)
        .await
        .map_err(|e| format!("socks5 connect reply: {e}"))?;
    if head[1] != 0 {
        return Err(format!("socks5: connect rejected (code {})", head[1]));
    }
    let addr_len = match head[3] {
        1 => 4,
        3 => {
            let mut l = [0u8; 1];
            stream
                .read_exact(&mut l)
                .await
                .map_err(|e| format!("socks5 reply addr: {e}"))?;
            l[0] as usize
        }
        4 => 16,
        other => return Err(format!("socks5: bad reply addr type {other}")),
    };
    let mut rest = vec![0u8; addr_len + 2];
    stream
        .read_exact(&mut rest)
        .await
        .map_err(|e| format!("socks5 reply addr: {e}"))?;
    Ok(())
}

/// Parse the numeric status code from a proxy CONNECT response status
/// line (`HTTP/1.1 200 …`). Only the code is ever used: the reason phrase
/// is proxy-controlled text that could echo credentials back into error
/// diagnostics (which the fetcher forwards verbatim), so it must never be
/// copied into an error string.
fn parse_http_connect_status(first_line: &str) -> Option<u16> {
    let mut parts = first_line.split_whitespace();
    let _version = parts.next()?;
    parts.next()?.parse().ok()
}

async fn http_connect(
    stream: &mut TcpStream,
    proxy: &ProxyAddr,
    target_host: &str,
    target_port: u16,
) -> Result<(), String> {
    use base64::Engine as _;
    let authority = format!("{target_host}:{target_port}");
    let mut req = format!("CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\n");
    if let Some(user) = &proxy.user {
        let creds = format!("{}:{}", user, proxy.pass.as_deref().unwrap_or(""));
        req.push_str(&format!(
            "Proxy-Authorization: Basic {}\r\n",
            base64::engine::general_purpose::STANDARD.encode(creds)
        ));
    }
    req.push_str("\r\n");
    stream
        .write_all(req.as_bytes())
        .await
        .map_err(|e| format!("http CONNECT: {e}"))?;
    // Read header block byte-wise until CRLFCRLF (bounded).
    let mut buf: Vec<u8> = Vec::with_capacity(512);
    let mut byte = [0u8; 1];
    while !buf.ends_with(b"\r\n\r\n") {
        if buf.len() >= 8192 {
            return Err("http CONNECT: response too large".into());
        }
        stream
            .read_exact(&mut byte)
            .await
            .map_err(|e| format!("http CONNECT reply: {e}"))?;
        buf.push(byte[0]);
    }
    let head = String::from_utf8_lossy(&buf);
    let first = head.lines().next().unwrap_or("");
    // Report only the numeric status (or a fixed malformed-response
    // diagnostic) — never the raw status line / reason phrase.
    match parse_http_connect_status(first) {
        Some(200) => Ok(()),
        Some(status) => Err(format!("http CONNECT rejected: HTTP {status}")),
        None => Err("http CONNECT rejected: malformed response".into()),
    }
}

/// steamroom `Transport` over a WebSocket established *inside* a proxy
/// tunnel: proxy CONNECT to the CM host, then TLS, then the WS handshake
/// (`/cmsocket/`). Modern Steam CM is WebSocket-only (the CM list today
/// contains no raw-TCP entries), so this mirrors steamroom's own
/// WebSocketTransport semantics over our tunneled stream.
type TunneledWsStream =
    tokio_tungstenite::WebSocketStream<tokio_rustls::client::TlsStream<Box<TcpStream>>>;

struct TunneledWebSocketTransport {
    sink: Mutex<futures_util::stream::SplitSink<TunneledWsStream, Message>>,
    stream: Mutex<futures_util::stream::SplitStream<TunneledWsStream>>,
}

impl TunneledWebSocketTransport {
    async fn connect(stream: TcpStream, host: &str, port: u16) -> Result<Self, String> {
        #[allow(deprecated)] // ring provider, as elsewhere in this crate
        let _ = rustls::crypto::ring::default_provider().install_default();
        let mut roots = rustls::RootCertStore::empty();
        for cert in rustls_native_certs::load_native_certs().certs {
            let _ = roots.add(cert);
        }
        let config = rustls::ClientConfig::builder()
            .with_root_certificates(roots)
            .with_no_client_auth();
        let connector = tokio_rustls::TlsConnector::from(std::sync::Arc::new(config));
        let server_name = rustls::pki_types::ServerName::try_from(host.to_owned())
            .map_err(|e| format!("bad CM server name {host}: {e}"))?;
        let tls = connector
            .connect(server_name, Box::new(stream))
            .await
            .map_err(|e| format!("TLS to CM server {host}:{port} failed: {e}"))?;
        let url = format!("wss://{host}:{port}/cmsocket/");
        let (ws, _resp) = tokio_tungstenite::client_async(&url, tls)
            .await
            .map_err(|e| format!("WebSocket handshake with {url} failed: {e}"))?;
        let (sink, stream) = ws.split();
        Ok(Self {
            sink: Mutex::new(sink),
            stream: Mutex::new(stream),
        })
    }
}

impl Transport for TunneledWebSocketTransport {
    fn send(
        &self,
        payload: &[u8],
    ) -> Pin<Box<dyn Future<Output = Result<(), SteamError>> + Send + '_>> {
        let msg = Message::Binary(payload.to_vec().into());
        Box::pin(async move {
            self.sink.lock().await.send(msg).await.map_err(|e| {
                SteamError::from(ConnectionError::Io(std::io::Error::new(
                    std::io::ErrorKind::BrokenPipe,
                    e,
                )))
            })?;
            Ok(())
        })
    }

    fn recv(&self) -> Pin<Box<dyn Future<Output = Result<Bytes, SteamError>> + Send + '_>> {
        Box::pin(async move {
            loop {
                let msg = self
                    .stream
                    .lock()
                    .await
                    .next()
                    .await
                    .ok_or_else(|| SteamError::from(ConnectionError::Disconnected))?
                    .map_err(|e| {
                        SteamError::from(ConnectionError::Io(std::io::Error::new(
                            std::io::ErrorKind::BrokenPipe,
                            e,
                        )))
                    })?;
                match msg {
                    Message::Binary(data) => return Ok(Bytes::from(data.to_vec())),
                    Message::Close(_) => {
                        return Err(SteamError::from(ConnectionError::Disconnected))
                    }
                    _ => continue, // skip ping/pong/text
                }
            }
        })
    }
}

const MAX_CM_ENDPOINT_ATTEMPTS: usize = 5;
const CM_CONNECT_BUDGET: Duration = Duration::from_secs(30);
const CM_ENDPOINT_TIMEOUT: Duration = Duration::from_secs(10);
const MAX_BROKER_RPC_ATTEMPTS: usize = 3;

/// Anonymous Steam CM session: owns the CM connection lifecycle (proxy /
/// directory configuration, cancellation, lazy connect/reconnect, and the
/// single-flight client slot) underneath CDN auth-token minting. Token
/// caching and recovery accounting live in [`AnonymousTokenBroker`].
pub struct AnonymousCmSession {
    cell_id: u32,
    login_id: Option<u32>,
    /// Optional proxy URL (`socks5://`, `socks5h://`, `http://`) for the CM
    /// connection itself. `https://` proxies fail clearly as config errors.
    proxy: Option<String>,
    /// Optional CM directory base URL override (primarily for tests).
    cm_directory_url: Option<String>,
    cancel: CancellationToken,
    client: Mutex<Option<SteamClient<LoggedIn>>>,
}

/// Outcome of a CM RPC attempted via
/// [`AnonymousCmSession::call_with_reconnect`].
pub(crate) enum RpcOutcome<T> {
    Success(T),
    DefinitiveNegative,
}

impl AnonymousCmSession {
    pub fn new(cell_id: u32, login_id: Option<u32>) -> Self {
        Self {
            cell_id,
            login_id,
            proxy: None,
            cm_directory_url: None,
            cancel: CancellationToken::new(),
            client: Mutex::new(None),
        }
    }

    pub fn with_proxy(&mut self, proxy: Option<String>) -> &mut Self {
        self.proxy = proxy;
        self
    }

    pub fn with_cancel(&mut self, cancel: CancellationToken) -> &mut Self {
        self.cancel = cancel;
        self
    }

    pub fn with_cm_directory_url(&mut self, url: Option<String>) -> &mut Self {
        self.cm_directory_url = url;
        self
    }

    pub fn cancel_token(&self) -> CancellationToken {
        self.cancel.clone()
    }

    pub fn cell_id(&self) -> u32 {
        self.cell_id
    }

    pub(crate) fn is_cancelled(&self) -> bool {
        self.cancel.is_cancelled()
    }

    pub(crate) fn validate_proxy_config(&self) -> Result<(), String> {
        if let Some(p) = &self.proxy {
            validate_proxy_url(p, true)?;
        }
        Ok(())
    }

    pub(crate) async fn lock_client(
        &self,
    ) -> Result<MutexGuard<'_, Option<SteamClient<LoggedIn>>>, String> {
        tokio::select! {
            biased;
            _ = self.cancel.cancelled() => Err("cancelled".to_owned()),
            g = self.client.lock() => Ok(g),
        }
    }

    async fn connect_anonymous(&self) -> std::result::Result<SteamClient<LoggedIn>, String> {
        if self.cancel.is_cancelled() {
            return Err("cancelled".to_owned());
        }
        // Validate proxy upfront so unsupported `https://` or malformed URLs
        // fail immediately without touching CM discovery or retries.
        if let Some(proxy_url) = &self.proxy {
            validate_proxy_url(proxy_url, true)?;
        }
        let budget_deadline = Instant::now() + CM_CONNECT_BUDGET;
        tokio::select! {
            biased;
            _ = self.cancel.cancelled() => Err("cancelled".to_owned()),
            res = tokio::time::timeout(CM_CONNECT_BUDGET, self.connect_inner(budget_deadline)) => {
                res.unwrap_or_else(|_| Err("anonymous CM login timed out".to_owned()))
            }
        }
    }

    async fn connect_inner(
        &self,
        budget_deadline: Instant,
    ) -> std::result::Result<SteamClient<LoggedIn>, String> {
        if let Some(proxy_url) = &self.proxy {
            let candidates = fetch_ws_cm_list_from_proxy(
                proxy_url,
                self.cell_id,
                self.cm_directory_url.as_deref(),
            )
            .await?;
            return connect_proxied_candidates(
                proxy_url,
                &candidates,
                self.cell_id,
                self.login_id,
                budget_deadline,
                &self.cancel,
            )
            .await;
        }
        let candidates =
            fetch_cm_servers_direct(self.cell_id, self.cm_directory_url.as_deref()).await;
        connect_direct_candidates(
            &candidates,
            self.cell_id,
            self.login_id,
            budget_deadline,
            &self.cancel,
        )
        .await
    }

    async fn cancellable_backoff(&self, delay: Duration) -> std::result::Result<(), String> {
        tokio::select! {
            biased;
            _ = self.cancel.cancelled() => Err("cancelled".to_owned()),
            _ = tokio::time::sleep(delay) => Ok(()),
        }
    }

    pub(crate) async fn call_with_reconnect<T, F>(
        &self,
        label: &str,
        overall_deadline: Instant,
        exhausted_msg: &str,
        guard: Option<MutexGuard<'_, Option<SteamClient<LoggedIn>>>>,
        mut op: F,
    ) -> Result<(RpcOutcome<T>, bool), String>
    where
        F: for<'a> FnMut(
            &'a SteamClient<LoggedIn>,
        )
            -> Pin<Box<dyn Future<Output = Result<T, SteamError>> + Send + 'a>>,
    {
        let mut client_guard = match guard {
            Some(g) => g,
            None => self.lock_client().await?,
        };
        let mut last_err: Option<String> = None;
        let mut recovered = false;

        for attempt in 0..MAX_BROKER_RPC_ATTEMPTS {
            if self.is_cancelled() {
                return Err("cancelled".to_owned());
            }
            if Instant::now() >= overall_deadline {
                break;
            }
            if attempt > 0 {
                recovered = true;
                let backoff = Duration::from_millis(250 * (1u64 << (attempt - 1)));
                self.cancellable_backoff(backoff).await?;
            }

            if client_guard.is_none() {
                match self.connect_anonymous().await {
                    Ok(c) => *client_guard = Some(c),
                    Err(e) => {
                        if e == "cancelled" || is_config_broker_error(&e) {
                            return Err(e);
                        }
                        last_err = Some(e);
                        continue;
                    }
                }
            }

            let rpc_timeout = overall_deadline
                .saturating_duration_since(Instant::now())
                .min(Duration::from_secs(15));
            if rpc_timeout.is_zero() {
                break;
            }
            let c = client_guard.as_ref().expect("just connected");
            let res = tokio::select! {
                biased;
                _ = self.cancel.cancelled() => return Err("cancelled".to_owned()),
                r = tokio::time::timeout(rpc_timeout, op(c)) => r,
            };

            match res {
                Ok(Ok(v)) => return Ok((RpcOutcome::Success(v), recovered)),
                Ok(Err(SteamError::Connection(ConnectionError::ServiceMethodFailed(code)))) => {
                    match classify_service_failure(code) {
                        ServiceFailureClass::DefinitiveNegative => {
                            return Ok((RpcOutcome::DefinitiveNegative, recovered));
                        }
                        ServiceFailureClass::InvalidSession => {
                            *client_guard = None;
                            last_err = Some(format!(
                                "CM session invalid (service result {code}); reconnecting"
                            ));
                            continue;
                        }
                        ServiceFailureClass::Transient => {
                            last_err =
                                Some(format!("CM {label} failed: service method failed: {code}"));
                            continue;
                        }
                    }
                }
                Ok(Err(e)) => {
                    *client_guard = None;
                    last_err = Some(format!("CM {label} failed: {e}"));
                    continue;
                }
                Err(_) => {
                    *client_guard = None;
                    last_err = Some(format!("CM {label} timed out"));
                    continue;
                }
            }
        }

        Err(last_err.unwrap_or_else(|| exhausted_msg.to_owned()))
    }
}

/// Lazy, single-flight anonymous CM token broker backed by `steamroom`.
///
/// Serializes CM RPC calls under a single `Mutex` because `steamroom`'s
/// `call_service_method` drives `recv_raw()` directly without a background
/// demultiplexer task. The CM connection lifecycle (connect, reconnect,
/// cancellation, proxy/directory configuration) lives in
/// [`AnonymousCmSession`]; this broker owns token caching, negative caching,
/// and recovery accounting on top of it.
pub struct AnonymousTokenBroker {
    session: AnonymousCmSession,
    cache: Mutex<HashMap<(u32, String), CachedToken>>,
    auth_needed: AtomicBool,
    recovery_count: AtomicU64,
}

impl AnonymousTokenBroker {
    pub fn new(cell_id: u32, login_id: Option<u32>) -> Self {
        Self {
            session: AnonymousCmSession::new(cell_id, login_id),
            cache: Mutex::new(HashMap::new()),
            auth_needed: AtomicBool::new(false),
            recovery_count: AtomicU64::new(0),
        }
    }

    pub fn with_proxy(mut self, proxy: Option<String>) -> Self {
        self.session.with_proxy(proxy);
        self
    }

    pub fn with_cancel(mut self, cancel: CancellationToken) -> Self {
        self.session.with_cancel(cancel);
        self
    }

    pub fn with_cm_directory_url(mut self, url: Option<String>) -> Self {
        self.session.with_cm_directory_url(url);
        self
    }

    pub fn auth_needed(&self) -> bool {
        self.auth_needed.load(Ordering::Relaxed)
    }

    pub fn recovery_count(&self) -> u64 {
        self.recovery_count.load(Ordering::Relaxed)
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

    async fn get_or_refresh_token(
        &self,
        app_id: u32,
        depot_id: u32,
        host: &str,
        rejected_suffix: Option<&str>,
    ) -> std::result::Result<Option<String>, String> {
        self.auth_needed.store(true, Ordering::Relaxed);
        if self.session.is_cancelled() {
            return Err("cancelled".to_owned());
        }
        let host_owned = host.to_owned();
        let cache_key = (depot_id, host_owned.clone());

        {
            let cache = self.cache.lock().await;
            if let Some(entry) = cache.get(&cache_key) {
                let stale_rejected =
                    rejected_suffix.is_some_and(|rej| entry.token_suffix.as_deref() == Some(rej));
                if entry.is_valid() && !stale_rejected {
                    return Ok(entry.token_suffix.clone());
                }
            }
        }

        let client_guard = self.session.lock_client().await?;

        // Re-check cache after acquiring the single-flight lock: concurrent
        // rejections of token A must reuse replacement token B instead of
        // invalidating B or causing a refresh storm.
        {
            let mut cache = self.cache.lock().await;
            if let Some(entry) = cache.get(&cache_key) {
                let stale_rejected =
                    rejected_suffix.is_some_and(|rej| entry.token_suffix.as_deref() == Some(rej));
                if entry.is_valid() && !stale_rejected {
                    return Ok(entry.token_suffix.clone());
                }
                if stale_rejected {
                    cache.remove(&cache_key);
                }
            }
        }

        // Validate proxy configuration before any recovery/reconnect attempts.
        self.session.validate_proxy_config()?;

        let overall_deadline = Instant::now() + Duration::from_secs(45);
        let recovered_this_call = rejected_suffix.is_some();

        let (outcome, recovered_from_helper) = match self
            .session
            .call_with_reconnect(
                "get_cdn_auth_token",
                overall_deadline,
                "CM token minting failed after bounded retries",
                Some(client_guard),
                |c| {
                    let host = host_owned.clone();
                    Box::pin(async move {
                        c.get_cdn_auth_token(AppId(app_id), DepotId(depot_id), &host)
                            .await
                    })
                },
            )
            .await
        {
            Ok(v) => v,
            Err(e) => return Err(e),
        };
        let auth = match outcome {
            RpcOutcome::DefinitiveNegative => {
                self.remember_negative(cache_key).await;
                return Ok(None);
            }
            RpcOutcome::Success(auth) => auth,
        };

        let raw_tok = auth.token.unwrap_or_default();
        let suffix = normalize_token_suffix(&raw_tok);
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
        if recovered_this_call || recovered_from_helper {
            self.recovery_count.fetch_add(1, Ordering::Relaxed);
        }
        Ok(Some(suffix))
    }
}

#[derive(Deserialize)]
struct CmListResponse {
    response: CmListResponseInner,
}

#[derive(Deserialize)]
struct CmListResponseInner {
    #[serde(default)]
    serverlist: Vec<CmServerEntry>,
}

#[derive(Deserialize)]
struct CmServerEntry {
    endpoint: String,
    #[serde(default)]
    r#type: String,
}

fn parse_endpoint_host_port(entry: &str) -> Option<(String, u16)> {
    let trimmed = entry.trim();
    if let Some(stripped) = trimmed.strip_prefix('[') {
        let (h, p) = stripped.split_once("]:")?;
        let port: u16 = p.parse().ok()?;
        if h.is_empty() || port == 0 {
            return None;
        }
        return Some((h.to_owned(), port));
    }
    let (host, port_str) = trimmed.rsplit_once(':')?;
    if host.is_empty() || host.contains(':') {
        return None;
    }
    let port: u16 = port_str.parse().ok()?;
    if port == 0 {
        return None;
    }
    Some((host.to_owned(), port))
}

fn parse_ws_cm_list_all(body: &str) -> std::result::Result<Vec<(String, u16)>, String> {
    let parsed: CmListResponse =
        serde_json::from_str(body).map_err(|e| format!("CM directory parse failed: {e}"))?;
    let mut out = Vec::new();
    let mut seen = HashSet::new();
    for entry in parsed.response.serverlist {
        if entry.r#type == "websockets" {
            if let Some(hp) = parse_endpoint_host_port(&entry.endpoint) {
                if seen.insert(hp.clone()) {
                    out.push(hp);
                }
            }
        }
    }
    if out.is_empty() {
        return Err("no WebSocket CM servers listed".to_owned());
    }
    Ok(out)
}

#[cfg(test)]
fn parse_ws_cm_list(body: &str) -> std::result::Result<(String, u16), String> {
    parse_ws_cm_list_all(body).map(|mut v| v.remove(0))
}

fn parse_cm_servers_all(body: &str) -> Vec<CmServer> {
    let Ok(parsed) = serde_json::from_str::<CmListResponse>(body) else {
        return Vec::new();
    };
    let mut tcp = Vec::new();
    let mut ws = Vec::new();
    let mut seen = HashSet::new();
    for entry in parsed.response.serverlist {
        let proto = match entry.r#type.as_str() {
            "netfilter" => Protocol::Tcp,
            "websockets" => Protocol::WebSocket,
            _ => continue,
        };
        if let Some((host, port)) = parse_endpoint_host_port(&entry.endpoint) {
            if seen.insert((host.clone(), port, matches!(proto, Protocol::WebSocket))) {
                let addr = if let Ok(ip) = host.parse::<std::net::IpAddr>() {
                    CmServerAddr::Resolved(std::net::SocketAddr::new(ip, port))
                } else {
                    CmServerAddr::Dns { host, port }
                };
                let srv = CmServer {
                    addr,
                    protocol: proto,
                };
                match proto {
                    Protocol::Tcp => tcp.push(srv),
                    Protocol::WebSocket => ws.push(srv),
                }
            }
        }
    }
    // A long list of TCP endpoints must not exhaust the budget before WebSocket.
    if !tcp.is_empty() && !ws.is_empty() {
        tcp.insert(1, ws.remove(0));
    }
    tcp.extend(ws);
    tcp
}

const DEFAULT_CM_DIRECTORY_URL: &str =
    "https://api.steampowered.com/ISteamDirectory/GetCMListForConnect/v1/";

fn cm_directory_url(override_base: Option<&str>, cell_id: u32) -> String {
    let base = override_base.unwrap_or(DEFAULT_CM_DIRECTORY_URL);
    let sep = if base.contains('?') { '&' } else { '?' };
    format!("{base}{sep}cellid={cell_id}")
}

async fn fetch_ws_cm_list_from_proxy(
    proxy_url: &str,
    cell_id: u32,
    override_base: Option<&str>,
) -> std::result::Result<Vec<(String, u16)>, String> {
    let client = crate::fetcher::build_client(Some(proxy_url))
        .map_err(|e| format!("{CONFIG_ERROR_PREFIX}proxied CM directory client failed: {e}"))?;
    let url = cm_directory_url(override_base, cell_id);
    let resp = tokio::time::timeout(Duration::from_secs(10), client.get(&url).send())
        .await
        .map_err(|_| "CM server list timed out".to_owned())?
        .map_err(|e| format!("CM server list failed: {}", e.without_url()))?;
    if !resp.status().is_success() {
        return Err(format!("CM server list HTTP {}", resp.status()));
    }
    let body = tokio::time::timeout(Duration::from_secs(10), resp.text())
        .await
        .map_err(|_| "CM server list body timed out".to_owned())?
        .map_err(|e| format!("CM server list read failed: {}", e.without_url()))?;
    parse_ws_cm_list_all(&body)
}

async fn fetch_cm_servers_direct(cell_id: u32, override_base: Option<&str>) -> Vec<CmServer> {
    let Ok(client) = crate::fetcher::build_client(None) else {
        return CmServer::defaults();
    };
    let url = cm_directory_url(override_base, cell_id);
    if let Ok(Ok(resp)) =
        tokio::time::timeout(Duration::from_secs(8), client.get(&url).send()).await
    {
        if resp.status().is_success() {
            if let Ok(Ok(body)) = tokio::time::timeout(Duration::from_secs(8), resp.text()).await {
                let list = parse_cm_servers_all(&body);
                if !list.is_empty() {
                    return list;
                }
            }
        }
    }
    CmServer::defaults()
}

async fn finish_anonymous_login(
    client: steamroom::client::SteamClient<steamroom::client::Ready>,
    cell_id: u32,
    login_id: Option<u32>,
) -> std::result::Result<SteamClient<LoggedIn>, String> {
    let mut builder = PreparedLoginBuilder::new(client).cell_id(cell_id);
    if let Some(lid) = login_id {
        builder = builder.login_id(lid);
    }
    builder
        .anonymous()
        .login()
        .await
        .map_err(|e| format!("anonymous CM login failed: {e}"))
}

async fn connect_proxied_candidates(
    proxy_url: &str,
    candidates: &[(String, u16)],
    cell_id: u32,
    login_id: Option<u32>,
    budget_deadline: Instant,
    cancel: &CancellationToken,
) -> std::result::Result<SteamClient<LoggedIn>, String> {
    let mut last_err = None;
    for (host, port) in candidates.iter().take(MAX_CM_ENDPOINT_ATTEMPTS) {
        if cancel.is_cancelled() {
            return Err("cancelled".to_owned());
        }
        let rem = budget_deadline.saturating_duration_since(Instant::now());
        if rem.is_zero() {
            break;
        }
        let per_attempt = rem.min(CM_ENDPOINT_TIMEOUT);
        let attempt = async {
            let stream = tunnel_connect(proxy_url, host, *port).await?;
            let transport = TunneledWebSocketTransport::connect(stream, host, *port).await?;
            let (client, _rx) = SteamClient::connect_ws(transport)
                .await
                .map_err(|e| format!("CM connect_ws (tunneled) failed: {e}"))?;
            let ready = client
                .prepare()
                .await
                .map_err(|e| format!("CM prepare failed: {e}"))?;
            finish_anonymous_login(ready, cell_id, login_id).await
        };
        let res = tokio::select! {
            biased;
            _ = cancel.cancelled() => return Err("cancelled".to_owned()),
            r = tokio::time::timeout(per_attempt, attempt) => {
                r.unwrap_or_else(|_| Err(format!("CM endpoint {host}:{port} timed out")))
            }
        };
        match res {
            Ok(logged_in) => return Ok(logged_in),
            Err(e) => {
                if is_config_broker_error(&e) {
                    return Err(e);
                }
                last_err = Some(e);
            }
        }
    }
    Err(last_err.unwrap_or_else(|| "all proxied CM endpoints failed".to_owned()))
}

async fn connect_direct_candidates(
    candidates: &[CmServer],
    cell_id: u32,
    login_id: Option<u32>,
    budget_deadline: Instant,
    cancel: &CancellationToken,
) -> std::result::Result<SteamClient<LoggedIn>, String> {
    let mut last_err = None;
    for server in candidates.iter().take(MAX_CM_ENDPOINT_ATTEMPTS) {
        if cancel.is_cancelled() {
            return Err("cancelled".to_owned());
        }
        let rem = budget_deadline.saturating_duration_since(Instant::now());
        if rem.is_zero() {
            break;
        }
        let per_attempt = rem.min(CM_ENDPOINT_TIMEOUT);
        let attempt = async {
            let ready = match server.protocol {
                Protocol::Tcp => {
                    let transport = TcpTransport::connect(server)
                        .await
                        .map_err(|e| format!("CM TCP connect failed: {e}"))?;
                    let (client, _rx) = SteamClient::connect(transport)
                        .await
                        .map_err(|e| format!("CM connect failed: {e}"))?;
                    let enc = client
                        .encrypt()
                        .await
                        .map_err(|e| format!("CM encrypt failed: {e}"))?;
                    enc.prepare()
                        .await
                        .map_err(|e| format!("CM prepare failed: {e}"))?
                }
                Protocol::WebSocket => {
                    let transport = WebSocketTransport::connect(server)
                        .await
                        .map_err(|e| format!("CM WebSocket connect failed: {e}"))?;
                    let (client, _rx) = SteamClient::connect_ws(transport)
                        .await
                        .map_err(|e| format!("CM connect_ws failed: {e}"))?;
                    client
                        .prepare()
                        .await
                        .map_err(|e| format!("CM prepare failed: {e}"))?
                }
            };
            finish_anonymous_login(ready, cell_id, login_id).await
        };
        let res = tokio::select! {
            biased;
            _ = cancel.cancelled() => return Err("cancelled".to_owned()),
            r = tokio::time::timeout(per_attempt, attempt) => {
                r.unwrap_or_else(|_| Err("CM endpoint connect timed out".to_owned()))
            }
        };
        match res {
            Ok(logged_in) => return Ok(logged_in),
            Err(e) => last_err = Some(e),
        }
    }
    Err(last_err.unwrap_or_else(|| "all CM endpoints failed".to_owned()))
}

impl TokenBroker for AnonymousTokenBroker {
    fn get_token(&self, app_id: u32, depot_id: u32, host: &str) -> TokenFuture<'_> {
        let host_owned = host.to_owned();
        Box::pin(async move {
            self.get_or_refresh_token(app_id, depot_id, &host_owned, None)
                .await
        })
    }

    fn refresh_token(
        &self,
        app_id: u32,
        depot_id: u32,
        host: &str,
        rejected_suffix: &str,
    ) -> TokenFuture<'_> {
        let host_owned = host.to_owned();
        let rejected = rejected_suffix.to_owned();
        Box::pin(async move {
            self.get_or_refresh_token(app_id, depot_id, &host_owned, Some(&rejected))
                .await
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

    #[test]
    fn classifies_service_failures() {
        // Definitive negatives: clean refusal for this (depot, host).
        for code in [
            EResultError::Fail,
            EResultError::AccessDenied,
            EResultError::InsufficientPrivilege,
            EResultError::InvalidParam,
            EResultError::FileNotFound,
        ] {
            assert_eq!(
                classify_service_failure(code),
                ServiceFailureClass::DefinitiveNegative,
                "{code:?}"
            );
        }
        // Transient service results must never become cached negatives.
        for code in [
            EResultError::Busy,
            EResultError::Timeout,
            EResultError::ServiceUnavailable,
            EResultError::NoConnection,
            EResultError::LimitExceeded,
            EResultError::RateLimitExceeded,
            EResultError::Pending,
            EResultError::Unknown(999),
        ] {
            assert_eq!(
                classify_service_failure(code),
                ServiceFailureClass::Transient,
                "{code:?}"
            );
        }
        // Dead/replaced session: drop the client and reconnect next time.
        for code in [
            EResultError::NotLoggedOn,
            EResultError::LogonSessionReplaced,
            EResultError::LoggedInElsewhere,
            EResultError::InvalidState,
            EResultError::EncryptionFailure,
        ] {
            assert_eq!(
                classify_service_failure(code),
                ServiceFailureClass::InvalidSession,
                "{code:?}"
            );
        }
    }

    #[test]
    fn parses_proxy_urls() {
        let p = parse_proxy_url("socks5://user:p%40ss@127.0.0.1:1080").unwrap();
        assert!(p.socks);
        assert_eq!(p.user.as_deref(), Some("user"));
        assert_eq!(p.pass.as_deref(), Some("p@ss"));
        assert_eq!(p.port, 1080);

        let p = parse_proxy_url("http://proxy.local").unwrap();
        assert!(!p.socks);
        assert_eq!(p.port, 80);
        assert_eq!(parse_proxy_url("http://proxy.local:80/").unwrap().port, 80);

        // Trailing slash parity with reqwest::Proxy::all.
        let p = parse_proxy_url("http://127.0.0.1:8080/").unwrap();
        assert!(!p.socks);
        assert_eq!(p.host, "127.0.0.1");
        assert_eq!(p.port, 8080);

        // socks5h with bracketed IPv6 and trailing slash + percent-encoded creds.
        let p = parse_proxy_url("socks5h://al%3Aice:p%40ss@[::1]:1080/").unwrap();
        assert!(p.socks);
        assert_eq!(p.host, "::1");
        assert_eq!(p.port, 1080);
        assert_eq!(p.user.as_deref(), Some("al:ice"));
        assert_eq!(p.pass.as_deref(), Some("p@ss"));

        // HTTPS proxy allowed at URL layer for CDN, explicitly rejected for CM.
        assert!(validate_proxy_url("https://proxy.local:8443/", false).is_ok());
        let cm_https_err = parse_proxy_url("https://alice:secret@proxy.local:8443/").unwrap_err();
        assert!(is_config_broker_error(&cm_https_err), "{cm_https_err}");
        assert!(!cm_https_err.contains("secret"));

        for bad in [
            "",
            "127.0.0.1:8080",
            "ftp://user:secret@x:21",
            "http://127.0.0.1:0/",
            "http://127.0.0.1:99999/",
            "http://127.0.0.1:abc/",
            "http://127.0.0.1:8080/extra",
            "http://[::1:8080",
        ] {
            let err = validate_proxy_url(bad, false).unwrap_err();
            assert!(
                !err.contains("secret"),
                "credential leaked for {bad}: {err}"
            );
        }
    }

    #[test]
    fn parses_ws_cm_list_filtering_protocol() {
        let body = r#"{
            "response": {
                "serverlist": [
                    {"endpoint": "1.2.3.4:27017", "type": "netfilter"},
                    {"endpoint": "1.2.3.5:27017", "type": "netfilter"},
                    {"endpoint": "ext1-iad1.steamserver.net:27019", "type": "websockets"},
                    {"endpoint": "ext2-iad1.steamserver.net:443", "type": "websockets"},
                    {"endpoint": "ext1-iad1.steamserver.net:27019", "type": "websockets"}
                ]
            }
        }"#;
        let parsed = parse_ws_cm_list(body).unwrap();
        assert_eq!(parsed.0, "ext1-iad1.steamserver.net");
        assert_eq!(parsed.1, 27019);
        let all_ws = parse_ws_cm_list_all(body).unwrap();
        assert_eq!(
            all_ws,
            vec![
                ("ext1-iad1.steamserver.net".to_owned(), 27019),
                ("ext2-iad1.steamserver.net".to_owned(), 443),
            ]
        );
        let all = parse_cm_servers_all(body);
        assert_eq!(all.len(), 4);
        assert_eq!(all[0].protocol, Protocol::Tcp);
        assert_eq!(all[1].protocol, Protocol::WebSocket);
        assert!(parse_ws_cm_list(r#"{"response":{"serverlist":[]}}"#).is_err());
    }

    #[tokio::test]
    async fn proxied_cm_falls_back_to_second_endpoint_through_proxy() {
        // Fake HTTP CONNECT proxy records every target authority requested.
        // First CM endpoint rejects CONNECT with 502; second accepts 200 (then
        // closes on TLS). We prove endpoint #1 and endpoint #2 were BOTH
        // attempted strictly through the proxy (zero direct connections).
        use tokio::io::{AsyncReadExt, AsyncWriteExt};
        let proxy_listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let proxy_port = proxy_listener.local_addr().unwrap().port();
        let seen = std::sync::Arc::new(std::sync::Mutex::new(Vec::<String>::new()));
        let seen_c = seen.clone();

        let proxy_task = tokio::spawn(async move {
            for idx in 0..2 {
                let (mut sock, _) = proxy_listener.accept().await.unwrap();
                let mut buf = Vec::new();
                let mut byte = [0u8; 1];
                while !buf.ends_with(b"\r\n\r\n") {
                    sock.read_exact(&mut byte).await.unwrap();
                    buf.push(byte[0]);
                }
                let text = String::from_utf8_lossy(&buf);
                let first = text.lines().next().unwrap_or("").to_owned();
                seen_c.lock().unwrap().push(first);
                if idx == 0 {
                    sock.write_all(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
                        .await
                        .unwrap();
                } else {
                    sock.write_all(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                        .await
                        .unwrap();
                    // Close immediately so TLS finishes fast without network.
                    let _ = sock.shutdown().await;
                }
            }
        });

        let proxy_url = format!("http://127.0.0.1:{proxy_port}/");
        let candidates = vec![
            ("cm-dead.invalid".to_owned(), 27019),
            ("cm-second.invalid".to_owned(), 27020),
        ];
        let cancel = CancellationToken::new();
        let err = connect_proxied_candidates(
            &proxy_url,
            &candidates,
            141,
            None,
            Instant::now() + Duration::from_secs(10),
            &cancel,
        )
        .await
        .err()
        .expect("CONNECT 502 then closed TLS must fail");
        proxy_task.await.unwrap();
        let recorded = seen.lock().unwrap().clone();
        assert_eq!(recorded.len(), 2, "must try both endpoints via proxy");
        assert!(
            recorded[0].contains("cm-dead.invalid:27019"),
            "{recorded:?}"
        );
        assert!(
            recorded[1].contains("cm-second.invalid:27020"),
            "{recorded:?}"
        );
        // Last diagnostic comes from the second endpoint (post-CONNECT TLS), not the first 502.
        assert!(err.contains("cm-second.invalid"), "{err}");
    }

    #[tokio::test]
    async fn proxied_cm_connect_respects_cancellation() {
        let cancel = CancellationToken::new();
        cancel.cancel();
        let err = connect_proxied_candidates(
            "http://127.0.0.1:9999/",
            &[("cm1.invalid".to_owned(), 27019)],
            0,
            None,
            Instant::now() + Duration::from_secs(10),
            &cancel,
        )
        .await
        .err()
        .expect("CONNECT 502 then closed TLS must fail");
        assert_eq!(err, "cancelled");
    }

    #[tokio::test]
    async fn cas_invalidation_only_evicts_rejected_token() {
        let broker = AnonymousTokenBroker::new(0, None);
        let key = (731u32, "cache.example".to_owned());
        broker.cache.lock().await.insert(
            key.clone(),
            CachedToken {
                token_suffix: Some("?__token__=tokenB".to_owned()),
                expires_at: Some(SystemTime::now() + Duration::from_secs(300)),
            },
        );
        // Concurrent waiter rejecting older tokenA must reuse tokenB without evicting or calling CM.
        let tok = broker
            .get_or_refresh_token(480, 731, "cache.example", Some("?__token__=tokenA"))
            .await
            .unwrap();
        assert_eq!(tok.as_deref(), Some("?__token__=tokenB"));
        assert!(broker.cache.lock().await.contains_key(&key));
    }

    #[tokio::test]
    async fn socks5_tunnel_handshake() {
        use tokio::io::{AsyncReadExt, AsyncWriteExt};
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = listener.local_addr().unwrap().port();
        let server = tokio::spawn(async move {
            let (mut sock, _) = listener.accept().await.unwrap();
            let mut head = [0u8; 2];
            sock.read_exact(&mut head).await.unwrap();
            assert_eq!(head[0], 5);
            let mut methods = vec![0u8; head[1] as usize];
            sock.read_exact(&mut methods).await.unwrap();
            sock.write_all(&[5, 0]).await.unwrap();
            let mut req = [0u8; 4];
            sock.read_exact(&mut req).await.unwrap();
            assert_eq!(&req, &[5, 1, 0, 3]);
            let mut lenb = [0u8; 1];
            sock.read_exact(&mut lenb).await.unwrap();
            let mut rest = vec![0u8; lenb[0] as usize + 2];
            sock.read_exact(&mut rest).await.unwrap();
            assert_eq!(&rest[..lenb[0] as usize], b"example.com");
            assert_eq!(&rest[lenb[0] as usize..], &[0x69, 0x89]); // 27017 BE
            sock.write_all(&[5, 0, 0, 1, 127, 0, 0, 1, 0, 80])
                .await
                .unwrap();
            let mut ping = [0u8; 4];
            sock.read_exact(&mut ping).await.unwrap();
            assert_eq!(&ping, b"ping");
        });
        let proxy = format!("socks5://127.0.0.1:{port}");
        let mut stream = tunnel_connect(&proxy, "example.com", 27017)
            .await
            .expect("socks5 tunnel establishes");
        stream.write_all(b"ping").await.unwrap();
        server.await.unwrap();
    }

    #[tokio::test]
    async fn http_connect_tunnel_handshake() {
        use tokio::io::{AsyncReadExt, AsyncWriteExt};
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = listener.local_addr().unwrap().port();
        let server = tokio::spawn(async move {
            let (mut sock, _) = listener.accept().await.unwrap();
            let mut buf = Vec::new();
            let mut byte = [0u8; 1];
            while !buf.ends_with(b"\r\n\r\n") {
                sock.read_exact(&mut byte).await.unwrap();
                buf.push(byte[0]);
            }
            let text = String::from_utf8_lossy(&buf);
            assert!(
                text.starts_with("CONNECT example.com:27017 HTTP/1.1"),
                "{text}"
            );
            assert!(
                text.contains("Proxy-Authorization: Basic "),
                "expected auth header: {text}"
            );
            sock.write_all(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                .await
                .unwrap();
        });
        let proxy = format!("http://user:pass@127.0.0.1:{port}");
        let _stream = tunnel_connect(&proxy, "example.com", 27017)
            .await
            .expect("http CONNECT tunnel establishes");
        server.await.unwrap();
    }

    #[test]
    fn parses_http_connect_status_code_only() {
        assert_eq!(
            parse_http_connect_status("HTTP/1.1 200 Connection Established"),
            Some(200)
        );
        assert_eq!(
            parse_http_connect_status("HTTP/1.1 407 Proxy Authentication Required"),
            Some(407)
        );
        // Malformed lines yield no code (caller reports a fixed
        // malformed-response diagnostic, never the raw line).
        assert_eq!(parse_http_connect_status("garbage SECRET-MARKER"), None);
        assert_eq!(parse_http_connect_status("HTTP/1.1"), None);
        assert_eq!(parse_http_connect_status("HTTP/1.1 SECRET-MARKER"), None);
        assert_eq!(parse_http_connect_status(""), None);
    }

    #[tokio::test]
    async fn http_connect_rejection_never_echoes_proxy_status_line() {
        // Regression: the broker error from a failed CONNECT tunnel is
        // forwarded into fetcher diagnostics. The proxy-controlled status
        // line (reason phrase / echoed secrets) must never appear in it —
        // only the numeric status.
        use tokio::io::{AsyncReadExt, AsyncWriteExt};
        const SECRET: &str = "SECRET-MARKER-xyz";
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = listener.local_addr().unwrap().port();
        let server = tokio::spawn(async move {
            let (mut sock, _) = listener.accept().await.unwrap();
            let mut buf = Vec::new();
            let mut byte = [0u8; 1];
            while !buf.ends_with(b"\r\n\r\n") {
                sock.read_exact(&mut byte).await.unwrap();
                buf.push(byte[0]);
            }
            sock.write_all(
                format!(
                    "HTTP/1.1 407 {SECRET} Required\r\nProxy-Authenticate: Basic realm=\"{SECRET}\"\r\n\r\n"
                )
                .as_bytes(),
            )
            .await
            .unwrap();
        });
        let proxy = format!("http://127.0.0.1:{port}");
        let err = tunnel_connect(&proxy, "example.com", 27017)
            .await
            .expect_err("CONNECT must be rejected with 407");
        server.await.unwrap();
        assert!(
            err.contains("407"),
            "numeric status should be reported, got: {err}"
        );
        assert!(
            !err.contains(SECRET),
            "proxy-controlled secret must never be echoed, got: {err}"
        );
    }
}
